import hashlib
import io
import json
import os
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
import requests
from docx import Document as DocxDocument

APP_DIR = Path(__file__).resolve().parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from brain.config import (  # noqa: E402
    ALERT_CHECK_INTERVAL_SECONDS,
    ALLOWED_CHAT_IDS,
    ALLOWED_USER_ID,
    CONFIG_DIR,
    DRY_RUN,
    HEARTBEAT_LOCK_FILE,
    LOCAL_TZ,
    MAX_ATTACHMENT_MB,
    MODEL_ID,
    OFFSET_FILE,
    REPO_DIR,
    TG_API,
    TOPICS_CACHE_FILE,
    acquire_single_instance_lock,
    setup_logger,
)
from brain.code_tools import run_python_sandbox  # noqa: E402
from brain.gemini_client import (  # noqa: E402
    GeminiHTTPError,
    call_gemini_with_retry,
    part_bytes,
    part_function_response,
    part_text,
)
from brain.garmin_tools import garmin_get_status  # noqa: E402
from brain.heartbeat import (  # noqa: E402
    format_heartbeat_status,
    run_heartbeat,
    set_heartbeat_paused,
)
from brain.google_tools import (  # noqa: E402
    GoogleTokenExpiredError,
    exec_create_event,
    exec_delete_event,
    exec_update_event,
)
from brain.local_llm import (  # noqa: E402
    LOCAL_CAMERIERE_TOOL_NAMES,
    build_compact_local_system_prompt,
    call_local_chat_completions,
    format_worker_busy_message,
    get_ai_mode,
    get_busy_worker_task,
    is_llama_ready,
    set_ai_mode,
)
from brain.local_media import (  # noqa: E402
    build_multimodal_user_content,
    is_mmproj_available,
    is_whisper_available,
    transcribe_audio_local,
)
from brain.memory_tools import (  # noqa: E402
    exec_delete_file,
    exec_undo,
    prepare_undo,
    save_attachment_to_repo,
    write_file,
)
from brain.queue_tools import check_local_queue, clear_pending_tasks, enqueue_local_task, enqueue_system_task  # noqa: E402
from brain.registry import ALL_TOOLS, TOOL_MAP  # noqa: E402
from brain.schemas import build_gemini_tools, build_openai_tools  # noqa: E402
from brain.security import (  # noqa: E402
    EXTERNAL_READ_TOOLS,
    enforce_config_permissions,
    is_note_tainted,
    mark_note_tainted,
    secure_write_text,
)
from brain.system_monitor import format_status_report, maybe_send_health_alerts  # noqa: E402
from brain.telegram_client import (  # noqa: E402
    clear_outbox_files,
    download_telegram_file_to_ram,
    flush_outbox_files,
    send_message,
    send_typing,
    tg_call,
)

logger = setup_logger("second-brain")

INSTANCE_LOCK_FILE = CONFIG_DIR / "bot.lock"
GEMINI_TOOL_DECLARATIONS = build_gemini_tools(ALL_TOOLS)
LOCAL_OPENAI_TOOLS = build_openai_tools(
    [fn for fn in ALL_TOOLS if fn.__name__ in LOCAL_CAMERIERE_TOOL_NAMES]
)

TOPIC_HISTORY: dict[tuple[int, int | None], list[dict]] = {}
MAX_HISTORY_TURNS = 5
HISTORY_TTL_SECONDS = 1800

PENDING_ACTIONS: dict[str, dict] = {}
PENDING_TTL_SECONDS = 900

MAX_LOOP_ITERATIONS = 8
MAX_TOOL_CALLS_PER_TURN = 12


def load_offset() -> int:
    if OFFSET_FILE.exists():
        try:
            return int(OFFSET_FILE.read_text(encoding="utf-8").strip())
        except Exception:
            return 0
    return 0


def save_offset(offset: int) -> None:
    secure_write_text(OFFSET_FILE, str(offset))


def load_topics() -> dict[str, str]:
    if TOPICS_CACHE_FILE.exists():
        try:
            return json.loads(TOPICS_CACHE_FILE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def save_topic_name(chat_id: int, thread_id: int, name: str) -> None:
    data = load_topics()
    data[f"{chat_id}:{thread_id}"] = name
    secure_write_text(TOPICS_CACHE_FILE, json.dumps(data, ensure_ascii=False, indent=2))
    logger.info(f"Topic registrato: chat={chat_id}, thread={thread_id}")


def get_topic_name(chat_id: int, thread_id: int | None) -> str:
    if thread_id is None:
        return "Chat Privata / Topic Generale"
    return load_topics().get(f"{chat_id}:{thread_id}", f"Topic #{thread_id}")


def get_topic_history(chat_id: int, thread_id: int | None) -> list[dict]:
    key = (chat_id, thread_id)
    now = time.time()
    entries = TOPIC_HISTORY.get(key, [])
    valid = [e for e in entries if now - e["ts"] <= HISTORY_TTL_SECONDS][-MAX_HISTORY_TURNS:]
    if valid:
        TOPIC_HISTORY[key] = valid
    else:
        TOPIC_HISTORY.pop(key, None)
    return valid


def append_topic_history(chat_id: int, thread_id: int | None, user_text: str, assistant_text: str) -> None:
    key = (chat_id, thread_id)
    entries = get_topic_history(chat_id, thread_id)
    entries.append({
        "user": user_text[:2000],
        "assistant": assistant_text[:2500],
        "ts": time.time(),
    })
    TOPIC_HISTORY[key] = entries[-MAX_HISTORY_TURNS:]


def extract_docx_text_in_ram(raw_bytes: bytes) -> str:
    doc = DocxDocument(io.BytesIO(raw_bytes))
    blocks: list[str] = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            cells = [c.text.strip().replace("\n", " ") for c in row.cells]
            if any(cells):
                blocks.append(" | ".join(cells))
    return "\n".join(blocks)


def _persist_attachment_notice(orig_filename: str, raw_bytes: bytes) -> dict:
    if DRY_RUN:
        return part_text(f"[Sistema DRY-RUN: salvataggio file originale '{orig_filename}' in allegati/ simulato.]")
    saved_rel = save_attachment_to_repo(orig_filename, raw_bytes)
    if saved_rel:
        return part_text(
            f"[Sistema: file originale '{orig_filename}' salvato in '{saved_rel}'. "
            f"Includi il link relativo [{orig_filename}]({saved_rel}) nella nota Markdown.]"
        )
    return part_text(
        f"[Sistema: file originale '{orig_filename}' non salvato su disco perché supera "
        f"la soglia di {MAX_ATTACHMENT_MB} MB; analizzato solo in RAM.]"
    )


def process_attachments(message: dict) -> tuple[list[dict], dict]:
    parts: list[dict] = []
    media_ctx: dict = {"images": [], "audios": [], "extra_texts": []}
    msg_id = message.get("message_id", int(time.time()))

    if message.get("photo"):
        best_photo = message["photo"][-1]
        img_bytes = download_telegram_file_to_ram(best_photo["file_id"])
        fname = f"foto_{msg_id}.jpg"
        parts.append(part_bytes(img_bytes, "image/jpeg"))
        media_ctx["images"].append((img_bytes, "image/jpeg"))
        notice_part = _persist_attachment_notice(fname, img_bytes)
        parts.append(notice_part)
        media_ctx["extra_texts"].append(notice_part["text"])

    voice_or_audio = message.get("voice") or message.get("audio") or message.get("video_note")
    if voice_or_audio:
        raw_mime = voice_or_audio.get("mime_type") or (
            "video/mp4" if message.get("video_note") else "audio/ogg"
        )
        mime = raw_mime.split(";", 1)[0].strip().lower() or "audio/ogg"
        audio_bytes = download_telegram_file_to_ram(voice_or_audio["file_id"])
        ext = (
            ".mp3" if "mpeg" in mime or "mp3" in mime
            else (".m4a" if "mp4" in mime or "m4a" in mime
            else (".wav" if "wav" in mime
            else ".ogg"))
        )
        fname = voice_or_audio.get("file_name") or f"vocale_{msg_id}{ext}"
        parts.append(part_bytes(audio_bytes, mime))
        media_ctx["audios"].append((audio_bytes, ext, mime))
        notice_part = _persist_attachment_notice(fname, audio_bytes)
        parts.append(notice_part)
        media_ctx["extra_texts"].append(notice_part["text"])

    doc = message.get("document")
    if doc:
        mime = doc.get("mime_type", "")
        fname = doc.get("file_name") or f"documento_{msg_id}.bin"
        raw_bytes = download_telegram_file_to_ram(doc["file_id"])

        if mime == "application/pdf" or fname.lower().endswith(".pdf"):
            parts.append(part_bytes(raw_bytes, "application/pdf"))
            media_ctx["extra_texts"].append(f"[Allegato PDF '{fname}' inviato.]")
        elif (
            mime == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            or fname.lower().endswith(".docx")
        ):
            extracted = extract_docx_text_in_ram(raw_bytes)
            txt_block = f"[Testo estratto dal documento DOCX '{fname}']:\n{extracted}"
            parts.append(part_text(txt_block))
            media_ctx["extra_texts"].append(txt_block)
        elif mime.startswith("text/") or fname.lower().endswith((".md", ".txt", ".csv", ".json")):
            text_data = raw_bytes.decode("utf-8", errors="replace")
            txt_block = f"[Contenuto file testuale '{fname}']:\n{text_data}"
            parts.append(part_text(txt_block))
            media_ctx["extra_texts"].append(txt_block)
        else:
            txt_block = f"[Allegato '{fname}' di tipo '{mime}' non supportato per l'estrazione testuale diretta.]"
            parts.append(part_text(txt_block))
            media_ctx["extra_texts"].append(txt_block)
        notice_part = _persist_attachment_notice(fname, raw_bytes)
        parts.append(notice_part)
        media_ctx["extra_texts"].append(notice_part["text"])

    return parts, media_ctx


def cleanup_expired_actions() -> None:
    now = time.time()
    expired = [k for k, v in PENDING_ACTIONS.items() if now - v["created_at"] > PENDING_TTL_SECONDS]
    for k in expired:
        del PENDING_ACTIONS[k]


def queue_confirmation(
    action_type: str,
    args: dict,
    summary_text: str,
    chat_id: int,
    thread_id: int | None,
) -> str:
    cleanup_expired_actions()
    action_id = uuid.uuid4().hex[:12]
    PENDING_ACTIONS[action_id] = {
        "action_type": action_type,
        "args": args,
        "chat_id": chat_id,
        "thread_id": thread_id,
        "created_at": time.time(),
    }
    markup = {
        "inline_keyboard": [[
            {"text": "✅ Conferma", "callback_data": f"confirm:{action_id}"},
            {"text": "❌ Annulla", "callback_data": f"cancel:{action_id}"},
        ]]
    }
    send_message(chat_id, summary_text, thread_id=thread_id, reply_markup=markup)
    return (
        "AZIONE IN ATTESA DI CONFERMA UMANA: Ho mostrato all'utente il riepilogo completo "
        "con i pulsanti Conferma/Annulla. Attendi la sua decisione senza ripetere la chiamata."
    )


def dispatch_tool(
    tool_name: str,
    args: dict,
    turn_state: dict,
    chat_id: int,
    thread_id: int | None,
) -> str:
    if tool_name in EXTERNAL_READ_TOOLS:
        turn_state["external_data_read"] = True
    elif tool_name == "read_file" and args.get("file_path"):
        if is_note_tainted(str(args["file_path"])):
            turn_state["external_data_read"] = True

    if tool_name == "delete_file":
        summary = (
            "⚠️ CONFERMA ELIMINAZIONE FILE MEMORIA\n\n"
            f"• File: {args.get('file_path')}\n"
            f"• Motivo: {args.get('reason')}"
        )
        return queue_confirmation("delete_file", args, summary, chat_id, thread_id)

    if tool_name == "delete_event":
        summary = (
            "⚠️ CONFERMA ELIMINAZIONE EVENTO CALENDAR\n\n"
            f"• Evento: {args.get('event_summary')}\n"
            f"• ID: {args.get('event_id')}"
        )
        return queue_confirmation("delete_event", args, summary, chat_id, thread_id)

    if tool_name in {"create_event", "update_event"} and args.get("attendees"):
        summary = (
            f"⚠️ CONFERMA EVENTO CALENDAR CON INVITATI ({tool_name})\n\n"
            f"• Titolo: {args.get('summary', '(invariato)')}\n"
            f"• Inizio: {args.get('start_iso', '(invariato)')}\n"
            f"• Fine: {args.get('end_iso', '(invariato)')}\n"
            f"• Luogo: {args.get('location', '-')}\n"
            f"• Invitati: {', '.join(args.get('attendees', []))}\n"
            f"• Descrizione: {args.get('description', '-')}"
        )
        return queue_confirmation(tool_name, args, summary, chat_id, thread_id)

    if tool_name == "write_file" and turn_state.get("external_data_read"):
        preview = str(args.get("content", ""))[:1500]
        summary = (
            "⚠️ CONFERMA SCRITTURA NOTA DA DATI ESTERNI\n\n"
            f"• File: {args.get('file_path')}\n"
            f"• Commit: {args.get('commit_message')}\n"
            f"• Anteprima contenuto:\n{preview}"
        )
        return queue_confirmation("write_file_tainted", args, summary, chat_id, thread_id)

    if tool_name == "run_python_sandbox" and turn_state.get("external_data_read"):
        preview = str(args.get("code", ""))[:1500]
        summary = (
            "⚠️ CONFERMA ESECUZIONE SCRIPT SANDBOX DOPO DATI ESTERNI\n\n"
            f"• Script: {args.get('script_name', 'task_script.py')}\n"
            f"• Anteprima codice:\n{preview}"
        )
        return queue_confirmation("run_python_sandbox", args, summary, chat_id, thread_id)

    fn = TOOL_MAP.get(tool_name)
    if not fn:
        return f"Errore: tool '{tool_name}' inesistente."
    try:
        return str(fn(**args))
    except GoogleTokenExpiredError as e:
        logger.error("Token OAuth Google scaduto o non valido.")
        send_message(
            chat_id,
            "🚨 AVVISO TOKEN GOOGLE: Le credenziali Google Workspace non sono più valide o sono scadute. "
            "Rigenera token.json su Windows con auth_setup.py e aggiornalo nella cartella config.",
            thread_id=thread_id,
        )
        return f"Errore autenticazione Google: {e}"
    except Exception as e:
        logger.error(f"Errore esecuzione tool {tool_name}: {type(e).__name__}")
        return f"Errore durante {tool_name}: {e}"


def build_system_instruction(topic_name: str) -> str:
    sp_path = REPO_DIR / "SYSTEM_PROMPT.md"
    idx_path = REPO_DIR / "INDEX.md"
    sys_prompt = sp_path.read_text(encoding="utf-8") if sp_path.exists() else "Sei il Secondo Cervello dell'utente."
    index_md = idx_path.read_text(encoding="utf-8") if idx_path.exists() else "(INDEX.md non ancora creato)"
    now_str = datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M (%A, %Z)")
    mode_banner = "MODALITÀ SIMULAZIONE (DRY-RUN ATTIVO)" if DRY_RUN else "PRODUZIONE"
    base_instruction = (
        f"{sys_prompt}\n\n"
        f"---\n"
        f"# Contesto Operativo Attuale\n"
        f"- Stato sistema: {mode_banner}\n"
        f"- Data e ora attuale: {now_str}\n"
        f"- Canale tematico Telegram attivo: {topic_name}\n\n"
        f"---\n"
        f"# Mappa Attuale del Repository (INDEX.md)\n"
        f"{index_md}"
    )
    try:
        from user_rules import inject_user_rules
        base_instruction = inject_user_rules(base_instruction, repo_dir=REPO_DIR)
    except Exception:
        pass
    return base_instruction


def _build_local_user_content(user_text: str, media_ctx: dict) -> tuple[str | list[dict], str]:
    text_blocks: list[str] = []
    notes: list[str] = []
    if user_text:
        text_blocks.append(user_text)
    for extra in media_ctx.get("extra_texts") or []:
        text_blocks.append(extra)

    for audio_item in media_ctx.get("audios") or []:
        audio_bytes, ext = audio_item[0], audio_item[1]
        transcript = transcribe_audio_local(audio_bytes, ext)
        if transcript:
            text_blocks.append(f"[Trascrizione locale vocale ({ext})]:\n{transcript}")
        else:
            notes.append(
                "Nota vocale non trascritta in locale (verifica installazione whisper.cpp e ffmpeg)."
            )

    combined_text = "\n\n".join(text_blocks).strip()
    images = media_ctx.get("images") or []
    if images:
        if is_mmproj_available():
            prompt_txt = combined_text or "Analizza l'immagine allegata e rispondi in italiano."
            return build_multimodal_user_content(prompt_txt, images), " ".join(notes)
        notes.append(
            "Visione locale non attiva (LLAMA_MMPROJ_PATH non configurato o file mancante)."
        )

    return combined_text, " ".join(notes)


def run_local_agent_turn(
    user_text: str,
    media_ctx: dict | None,
    chat_id: int,
    thread_id: int | None,
    turn_state: dict | None = None,
    fallback_notice: str = "",
) -> str:
    """Esegue un turno sul motore AI locale llama-server rispettando lo slot singolo e tutti i lock di sicurezza."""
    busy_task = get_busy_worker_task()
    if busy_task is not None:
        return format_worker_busy_message(busy_task)

    if not is_llama_ready(timeout=2.5):
        return (
            "Motore AI locale (llama-server su 127.0.0.1:8080) non raggiungibile o ancora in caricamento. "
            "Riprova tra qualche istante oppure imposta /locale off per usare solo Gemini Cloud."
        )

    topic_name = get_topic_name(chat_id, thread_id)
    system_prompt = build_compact_local_system_prompt(topic_name)
    try:
        from skill_manager import inject_matching_skills
        system_prompt = inject_matching_skills(system_prompt, user_text)
    except Exception:
        pass
    user_content, media_note = _build_local_user_content(user_text, media_ctx or {})
    if not user_content:
        if media_note:
            return media_note
        return "Inviami un testo o un allegato supportato per la modalità locale."

    history_entries = get_topic_history(chat_id, thread_id)
    try:
        from compactor import compact_history
        compacted, was_compacted = compact_history(history_entries, threshold_tokens=4000, compact_ratio=0.70)
        if was_compacted:
            TOPIC_HISTORY[(chat_id, thread_id)] = compacted
            history_entries = compacted
    except Exception:
        pass

    messages: list[dict] = [{"role": "system", "content": system_prompt}]
    for turn in history_entries[-3:]:
        messages.append({"role": "user", "content": turn["user"][:1000]})
        messages.append({"role": "assistant", "content": turn["assistant"][:1200]})
    messages.append({"role": "user", "content": user_content})

    state = turn_state if turn_state is not None else {"external_data_read": False}
    total_tool_calls = 0

    try:
        for _ in range(MAX_LOOP_ITERATIONS):
            send_typing(chat_id, thread_id)
            resp_json = call_local_chat_completions(
                messages=messages,
                tools=LOCAL_OPENAI_TOOLS,
                max_tokens=1536,
                timeout=300,
            )
            msg = resp_json["choices"][0]["message"]
            tool_calls = msg.get("tool_calls") or []

            assistant_msg: dict = {
                "role": "assistant",
                "content": msg.get("content") or "",
            }
            if tool_calls:
                assistant_msg["tool_calls"] = tool_calls
            messages.append(assistant_msg)

            if not tool_calls:
                final_reply = (msg.get("content") or "").strip() or "Operazione completata."
                prefix_parts = [p for p in (fallback_notice, media_note) if p]
                if prefix_parts:
                    final_reply = "\n".join(prefix_parts) + "\n\n" + final_reply
                flush_outbox_files(chat_id, thread_id)
                append_topic_history(
                    chat_id,
                    thread_id,
                    user_text or "[Allegato inviato]",
                    final_reply,
                )
                return final_reply

            for tc in tool_calls:
                total_tool_calls += 1
                if total_tool_calls > MAX_TOOL_CALLS_PER_TURN:
                    clear_outbox_files()
                    return "Ho raggiunto il limite massimo di operazioni per un singolo turno locale."

                tc_id = tc.get("id", f"local_call_{total_tool_calls}")
                fn_info = tc.get("function") or {}
                fn_name = fn_info.get("name", "")
                raw_args = fn_info.get("arguments", "{}")
                try:
                    args_dict = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args or {})
                except Exception as je:
                    result_str = f"Errore parsing argomenti JSON per {fn_name}: {je}"
                else:
                    logger.info(f"[LOCALE] Tool call: {fn_name} | keys={list(args_dict.keys())}")
                    result_str = dispatch_tool(
                        tool_name=fn_name,
                        args=args_dict,
                        turn_state=state,
                        chat_id=chat_id,
                        thread_id=thread_id,
                    )

                messages.append({
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "content": result_str,
                })

        clear_outbox_files()
        return "Ho raggiunto il limite massimo di passaggi per questo turno locale."
    except Exception as exc:
        clear_outbox_files()
        logger.error(f"Errore esecuzione motore locale: {type(exc).__name__}")
        return f"Errore comunicazione con il motore AI locale: {exc}"


def transcribe_audio_gemini(audio_bytes: bytes, mime_type: str = "audio/ogg") -> str | None:
    """Fallback cloud transcription via Gemini when local whisper.cpp is unavailable."""
    if not audio_bytes:
        return None
    try:
        resp_json = call_gemini_with_retry(
            contents=[{
                "role": "user",
                "parts": [
                    part_bytes(audio_bytes, mime_type),
                    part_text(
                        "Trascrivi fedelmente questo messaggio audio in testo semplice. "
                        "Rispondi SOLO con la trascrizione, senza commenti o prefissi."
                    ),
                ],
            }],
            system_instruction="Sei un trascrittore audio fedele. Restituisci esclusivamente il testo pronunciato.",
            tools_decl=None,
            thinking_level=None,
            temperature=0.0,
        )
        candidates = resp_json.get("candidates") or []
        if not candidates:
            return None
        parts = (candidates[0].get("content") or {}).get("parts") or []
        text = "".join(p["text"] for p in parts if "text" in p and not p.get("thought")).strip()
        return text or None
    except Exception as exc:
        logger.warning(f"Trascrizione fallback Gemini non riuscita: {type(exc).__name__}")
        return None


def transcribe_voice_with_fallback(audio_bytes: bytes, ext: str = ".ogg", mime_type: str = "audio/ogg") -> tuple[str | None, str]:
    """Try local whisper.cpp first, then Gemini cloud fallback (unless /locale on).

    Returns ``(transcript, engine_used)`` where ``engine_used`` is
    ``"whisper"``, ``"gemini"``, or ``"none"``.
    """
    transcript = transcribe_audio_local(audio_bytes, ext)
    if transcript:
        return transcript, "whisper"

    if get_ai_mode() != "on":
        cloud_transcript = transcribe_audio_gemini(audio_bytes, mime_type=mime_type)
        if cloud_transcript:
            return cloud_transcript, "gemini"

    return None, "none"


def handle_voice_message(
    user_text: str,
    attachment_parts: list[dict],
    media_ctx: dict,
    chat_id: int,
    thread_id: int | None,
) -> str:
    """Guarantee a clear reply for incoming Telegram voice/audio/video_note messages."""
    audio_item = media_ctx["audios"][0]
    audio_bytes, ext = audio_item[0], audio_item[1]
    mime_type = audio_item[2] if len(audio_item) > 2 else "audio/ogg"

    transcript, engine = transcribe_voice_with_fallback(audio_bytes, ext=ext, mime_type=mime_type)
    if not transcript:
        # If local mode is off/auto, still let run_agent_turn try multimodal Gemini directly
        if get_ai_mode() != "on" and attachment_parts:
            fallback_prompt = user_text or "Ascolta il messaggio vocale allegato e rispondi chiaramente in italiano."
            return run_agent_turn(fallback_prompt, attachment_parts, chat_id, thread_id, media_ctx=media_ctx)
        return (
            "Non sono riuscito a trascrivere il messaggio vocale: "
            "whisper.cpp/ffmpeg non sono disponibili in locale e Gemini non è utilizzabile "
            "in modalità /locale on. Prova a disattivare /locale on (/locale auto) oppure invia testo."
        )

    effective_text = f"{user_text}\n\n{transcript}".strip() if user_text else transcript
    # Pass the clean transcript + attachment reference (without duplicating raw audio bytes)
    non_audio_parts = [p for p in attachment_parts if "inlineData" not in p]
    reply = run_agent_turn(effective_text, non_audio_parts, chat_id, thread_id, media_ctx={"images": [], "audios": [], "extra_texts": media_ctx.get("extra_texts") or []})
    header = f"🎙️ Trascrizione ({engine}): {transcript}"
    return f"{header}\n\n{reply}"


def run_agent_turn(
    user_text: str,
    attachment_parts: list[dict],
    chat_id: int,
    thread_id: int | None,
    media_ctx: dict | None = None,
) -> str:
    clear_outbox_files()
    ai_mode = get_ai_mode()
    turn_state = {"external_data_read": False}

    if ai_mode == "on":
        return run_local_agent_turn(
            user_text=user_text,
            media_ctx=media_ctx,
            chat_id=chat_id,
            thread_id=thread_id,
            turn_state=turn_state,
            fallback_notice="[Modalità locale attiva (/locale on)]",
        )

    topic_name = get_topic_name(chat_id, thread_id)
    system_instruction = build_system_instruction(topic_name)
    try:
        from skill_manager import inject_matching_skills
        system_instruction = inject_matching_skills(system_instruction, user_text)
    except Exception:
        pass

    history_entries = get_topic_history(chat_id, thread_id)
    try:
        from compactor import compact_history
        compacted, was_compacted = compact_history(history_entries, threshold_tokens=4000, compact_ratio=0.70)
        if was_compacted:
            TOPIC_HISTORY[(chat_id, thread_id)] = compacted
            history_entries = compacted
    except Exception:
        pass

    contents: list[dict] = []
    for turn in history_entries:
        contents.append({"role": "user", "parts": [part_text(turn["user"])]})
        contents.append({"role": "model", "parts": [part_text(turn["assistant"])]})

    user_parts: list[dict] = []
    if user_text:
        user_parts.append(part_text(user_text))
    user_parts.extend(attachment_parts)
    if not user_parts:
        return "Inviami un testo, un link web o un allegato (PDF, foto, vocale o .docx)."

    contents.append({"role": "user", "parts": user_parts})
    total_tool_calls = 0

    try:
        for _ in range(MAX_LOOP_ITERATIONS):
            send_typing(chat_id, thread_id)
            resp_json = call_gemini_with_retry(
                contents=contents,
                system_instruction=system_instruction,
                tools_decl=GEMINI_TOOL_DECLARATIONS,
                thinking_level="MEDIUM",
            )

            candidates = resp_json.get("candidates") or []
            if not candidates:
                clear_outbox_files()
                block = resp_json.get("promptFeedback", {}).get("blockReason")
                if block:
                    return f"⚠️ Richiesta bloccata dai filtri di sicurezza Gemini ({block})."
                return "Nessuna risposta ricevuta da Gemini."

            model_content = candidates[0].get("content") or {}
            parts = model_content.get("parts") or []
            function_calls = [p["functionCall"] for p in parts if "functionCall" in p]

            if not function_calls:
                text_chunks = [p["text"] for p in parts if "text" in p and not p.get("thought")]
                final_reply = "".join(text_chunks).strip() or "Operazione completata."
                flush_outbox_files(chat_id, thread_id)
                append_topic_history(
                    chat_id,
                    thread_id,
                    user_text or "[Allegato inviato]",
                    final_reply,
                )
                return final_reply

            contents.append(model_content)

            response_parts = []
            for fc in function_calls:
                total_tool_calls += 1
                if total_tool_calls > MAX_TOOL_CALLS_PER_TURN:
                    logger.warning("Raggiunto limite massimo chiamate tool nel turno.")
                    clear_outbox_files()
                    return "Ho raggiunto il limite massimo di operazioni per un singolo turno. Riprova con una richiesta più mirata."

                fc_name = fc["name"]
                args_dict = dict(fc.get("args") or {})
                logger.info(f"Tool call: {fc_name} | keys={list(args_dict.keys())}")
                result_str = dispatch_tool(
                    tool_name=fc_name,
                    args=args_dict,
                    turn_state=turn_state,
                    chat_id=chat_id,
                    thread_id=thread_id,
                )
                response_parts.append(part_function_response(fc_name, result_str))

            contents.append({"role": "user", "parts": response_parts})

        clear_outbox_files()
        return "Ho raggiunto il limite massimo di passaggi per questo turno. Suddividi la richiesta in due passaggi."

    except (GeminiHTTPError, requests.RequestException) as e:
        clear_outbox_files()
        is_net_error = isinstance(e, requests.RequestException)
        status_code = None if is_net_error else e.status_code
        can_fallback = ai_mode == "auto" and (is_net_error or status_code in {429, 503})
        if can_fallback:
            reason = "errore di rete/timeout" if is_net_error else f"HTTP {status_code}"
            logger.warning(f"Gemini non disponibile ({reason}), attivazione paracadute offline locale...")
            return run_local_agent_turn(
                user_text=user_text,
                media_ctx=media_ctx,
                chat_id=chat_id,
                thread_id=thread_id,
                turn_state=turn_state,
                fallback_notice=f"[Riserva offline locale attiva — Gemini {reason}]",
            )
        if status_code == 429:
            return (
                "⏳ Quota gratuita Gemini temporaneamente esaurita (errore 429 - troppe richieste al minuto). "
                "Attendi 30–60 secondi e riprova."
            )
        if is_net_error:
            logger.error(f"Errore di rete Gemini: {type(e).__name__}")
            return "⚠️ Errore di rete o timeout nella comunicazione con Gemini API. Riprova tra qualche istante."
        logger.error(f"Errore API Gemini: status={status_code}")
        return f"⚠️ Errore nella comunicazione con Gemini API (HTTP {status_code}). Riprova tra qualche istante."


def handle_callback_query(cb: dict) -> None:
    sender_id = cb.get("from", {}).get("id")
    cb_id = cb["id"]
    msg = cb.get("message", {})
    chat_id = msg.get("chat", {}).get("id")
    message_id = msg.get("message_id")
    thread_id = msg.get("message_thread_id")

    if sender_id != ALLOWED_USER_ID:
        logger.warning(f"Callback non autorizzato ignorato: user={sender_id}")
        return
    if ALLOWED_CHAT_IDS and chat_id not in ALLOWED_CHAT_IDS:
        logger.warning(f"Callback da chat non in whitelist ignorato: chat={chat_id}")
        return

    tg_call("answerCallbackQuery", {"callback_query_id": cb_id})

    data = cb.get("data", "")
    if ":" not in data:
        return
    decision, action_id = data.split(":", 1)
    if decision == "reject_feature":
        import feature_proposer
        updated = feature_proposer.update_feature_status(action_id, "rejected")
        label = updated.get("title", action_id) if updated else action_id
        tg_call("editMessageText", {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": f"Proposta feature saltata: {label}",
            "link_preview_options": {"is_disabled": True},
        })
        return

    if decision == "approve_feature":
        import feature_proposer
        updated = feature_proposer.update_feature_status(action_id, "approved")
        if not updated:
            tg_call("editMessageText", {
                "chat_id": chat_id,
                "message_id": message_id,
                "text": "Proposta feature non trovata o già rimossa.",
                "link_preview_options": {"is_disabled": True},
            })
            return
        enqueue_system_task(
            title=f"Implementa feature: {updated.get('title', action_id)}",
            instructions=str(updated.get("plan") or ""),
            context_files=action_id,
            tool_groups="self_improve_feature",
            notify_on_complete=True,
            dedupe_key=f"feature_{action_id}",
        )
        tg_call("editMessageText", {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": f"Feature approvata e messa in coda per Qwen locale (con validazione py_compile + pytest): {updated.get('title')}",
            "link_preview_options": {"is_disabled": True},
        })
        return

    action = PENDING_ACTIONS.pop(action_id, None)

    if not action or (time.time() - action["created_at"] > PENDING_TTL_SECONDS):
        tg_call("editMessageText", {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": "⏳ Questa richiesta è scaduta o è già stata elaborata.",
            "link_preview_options": {"is_disabled": True},
        })
        return

    if action["chat_id"] != chat_id or action["thread_id"] != thread_id:
        logger.warning("Mismatch chat/thread su conferma Inline Keyboard.")
        return

    if decision == "cancel":
        tg_call("editMessageText", {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": "❌ Azione annullata.",
            "link_preview_options": {"is_disabled": True},
        })
        return

    if decision == "confirm":
        atype = action["action_type"]
        args = action["args"]
        try:
            if atype == "delete_file":
                outcome = exec_delete_file(**args)
            elif atype == "delete_event":
                outcome = exec_delete_event(**args)
            elif atype == "create_event":
                outcome = exec_create_event(**args)
            elif atype == "update_event":
                outcome = exec_update_event(**args)
            elif atype == "write_file_tainted":
                outcome = write_file(**args)
                if args.get("file_path"):
                    mark_note_tainted(str(args["file_path"]))
            elif atype == "run_python_sandbox":
                outcome = run_python_sandbox(**args)
            elif atype == "git_undo":
                outcome = exec_undo()
            else:
                outcome = "Azione sconosciuta."
            final_text = f"✅ Confermato ed eseguito:\n{outcome}"
        except Exception as e:
            logger.error(f"Errore esecuzione confermata ({atype}): {type(e).__name__}")
            final_text = f"❌ Errore durante l'esecuzione: {e}"

        tg_call("editMessageText", {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": final_text,
            "link_preview_options": {"is_disabled": True},
        })

def handle_aggiorna_command(chat_id: int, thread_id: int | None, sender_id: int) -> None:
    if sender_id != ALLOWED_USER_ID:
        return

    app_dir = Path(__file__).resolve().parent
    repo_dir = Path(
        os.environ.get("REPO_DIR", str(Path.home() / "storage" / "shared" / "SecondBrain"))
    ).resolve()

    send_message(chat_id, "🔄 Aggiornamento codice da GitHub in corso...", thread_id=thread_id)

    # 1. Scarica gli ultimi commit dal ramo main
    try:
        pull_res = subprocess.run(
            ["git", "-C", str(app_dir), "pull", "--ff-only"],
            capture_output=True,
            text=True,
            timeout=45,
        )
    except Exception as exc:
        send_message(chat_id, f"❌ Errore esecuzione git pull: {exc}", thread_id=thread_id)
        return

    pull_out = (pull_res.stdout or pull_res.stderr or "").strip()
    if pull_res.returncode != 0:
        send_message(
            chat_id,
            f"❌ Errore durante git pull:\n{pull_out[:1500]}",
            thread_id=thread_id,
        )
        return

    # 2. Verifica sintassi Python prima di riavviare (evita crash loop)
    py_files = (
        [str(p) for p in app_dir.glob("*.py")]
        + [str(p) for p in (app_dir / "brain").glob("*.py")]
        + ([str(p) for p in (app_dir / "tools").glob("*.py")] if (app_dir / "tools").exists() else [])
    )
    if py_files:
        compile_res = subprocess.run(
            [sys.executable, "-m", "py_compile", *py_files],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if compile_res.returncode != 0:
            err_msg = (compile_res.stderr or compile_res.stdout or "").strip()
            send_message(
                chat_id,
                f"❌ Riavvio annullato (errore di sintassi):\n{err_msg[:1500]}",
                thread_id=thread_id,
            )
            return

    # 3. Allinea SYSTEM_PROMPT.md nella memoria condivisa Syncthing/Obsidian
    src_prompt = app_dir / "SYSTEM_PROMPT.md"
    dst_prompt = repo_dir / "SYSTEM_PROMPT.md"
    prompt_status = "SYSTEM_PROMPT.md: già allineato"
    if src_prompt.exists():
        src_bytes = src_prompt.read_bytes()
        dst_bytes = dst_prompt.read_bytes() if dst_prompt.exists() else b""
        if src_bytes != dst_bytes:
            dst_prompt.write_bytes(src_bytes)
            prompt_status = "SYSTEM_PROMPT.md: aggiornato"

    req_note = ""
    if "requirements.txt" in pull_out:
        req_note = "\n⚠️ requirements.txt modificato: esegui pip install via SSH se hai aggiunto librerie."

    # 4. Riavvia local_worker.py e bot.py tramite i watchdog di start-second-brain.sh
    subprocess.run(["pkill", "-f", "[p]ython.*local_worker.py"], check=False)

    summary = (
        "✅ Aggiornamento completato\n\n"
        f"• Git: {pull_out[:800]}\n"
        f"• {prompt_status}"
        f"{req_note}\n\n"
        "♻️ Riavvio di bot.py e local_worker.py in corso (torno online tra ~5 secondi, Qwen 3.5 9B resta in RAM)."
    )
    send_message(chat_id, summary, thread_id=thread_id)

    logger.info("Riavvio programmato tramite comando /aggiorna.")
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)

def main() -> None:
    enforce_config_permissions()
    _lock_fh = acquire_single_instance_lock(INSTANCE_LOCK_FILE, logger)  # noqa: F841
    logger.info(f"Avvio Secondo Cervello Bot | model={MODEL_ID} | dry_run={DRY_RUN}")

    offset = load_offset()
    last_health_check_ts = 0.0
    while True:
        try:
            now_ts = time.time()
            if now_ts - last_health_check_ts >= ALERT_CHECK_INTERVAL_SECONDS:
                last_health_check_ts = now_ts
                maybe_send_health_alerts(send_message)

            resp = requests.get(
                f"{TG_API}/getUpdates",
                params={
                    "offset": offset,
                    "timeout": 30,
                    "allowed_updates": json.dumps(["message", "callback_query"]),
                },
                timeout=40,
            ).json()

            if not resp.get("ok"):
                time.sleep(3)
                continue

            for update in resp.get("result", []):
                offset = update["update_id"] + 1
                save_offset(offset)

                if "callback_query" in update:
                    handle_callback_query(update["callback_query"])
                    continue

                message = update.get("message")
                if not message:
                    continue

                sender_id = message.get("from", {}).get("id")
                chat_id = message["chat"]["id"]
                thread_id = message.get("message_thread_id")

                if sender_id != ALLOWED_USER_ID:
                    logger.warning(f"Messaggio ignorato da user non autorizzato: {sender_id}")
                    continue

                user_text = (message.get("text") or message.get("caption") or "").strip()

                if user_text.startswith("/chatid"):
                    send_message(
                        chat_id,
                        f"🆔 Chat ID: `{chat_id}`\n🧵 Thread ID: `{thread_id}`",
                        thread_id=thread_id,
                    )
                    continue

                if ALLOWED_CHAT_IDS and chat_id not in ALLOWED_CHAT_IDS:
                    logger.warning(f"Chat non in whitelist ignorata: chat={chat_id}")
                    continue

                if "forum_topic_created" in message and thread_id:
                    save_topic_name(chat_id, thread_id, message["forum_topic_created"]["name"])
                    continue
                if "forum_topic_edited" in message and thread_id:
                    new_name = message["forum_topic_edited"].get("name")
                    if new_name:
                        save_topic_name(chat_id, thread_id, new_name)
                    continue

                if user_text.startswith("/"):
                    try:
                        import telemetry
                        telemetry.log_user_command(user_text)
                    except Exception:
                        pass

                if user_text.startswith("/stato"):
                    send_message(chat_id, format_status_report(), thread_id=thread_id)
                    continue

                if user_text.startswith("/heartbeat"):
                    parts_hb = user_text.split(maxsplit=1)
                    sub_hb = parts_hb[1].strip().lower() if len(parts_hb) > 1 else "status"
                    if sub_hb in {"", "status"}:
                        send_message(chat_id, format_heartbeat_status(), thread_id=thread_id)
                    elif sub_hb == "pause":
                        set_heartbeat_paused(True)
                        send_message(chat_id, "Heartbeat H24 messo in pausa. Usa /heartbeat resume per riattivarlo.", thread_id=thread_id)
                    elif sub_hb == "resume":
                        set_heartbeat_paused(False)
                        send_message(chat_id, "Heartbeat H24 riattivato.", thread_id=thread_id)
                    elif sub_hb == "now":
                        send_message(
                            chat_id,
                            "Avvio ciclo Heartbeat in background. Agirà in silenzio e notificherà solo se necessario.",
                            thread_id=thread_id,
                        )

                        def _run_hb_bg() -> None:
                            lock_fh = acquire_single_instance_lock(HEARTBEAT_LOCK_FILE, logger, exit_on_fail=False)
                            if lock_fh is None:
                                logger.info("Heartbeat già in esecuzione, richiesta /heartbeat now ignorata.")
                                return
                            try:
                                run_heartbeat(force=False)
                            except Exception as hb_exc:
                                logger.error(f"Errore esecuzione /heartbeat now: {type(hb_exc).__name__}")
                            finally:
                                lock_fh.close()

                        threading.Thread(target=_run_hb_bg, daemon=True, name="heartbeat-now").start()
                    else:
                        send_message(
                            chat_id,
                            "Uso: /heartbeat | /heartbeat status | /heartbeat now | /heartbeat pause | /heartbeat resume",
                            thread_id=thread_id,
                        )
                    continue

                if user_text.startswith("/garmin"):
                    parts_gm = user_text.split()
                    sub_gm = parts_gm[1].strip().lower() if len(parts_gm) > 1 else "sync"
                    if sub_gm == "status":
                        send_message(chat_id, garmin_get_status(), thread_id=thread_id)
                    else:
                        days_arg = 2
                        if len(parts_gm) > 2 and parts_gm[2].isdigit():
                            days_arg = max(1, min(int(parts_gm[2]), 30))
                        ack = enqueue_local_task(
                            title=f"Sincronizzazione Garmin Connect ({days_arg}g)",
                            instructions=(
                                f"Esegui subito la sincronizzazione Garmin Connect degli ultimi {days_arg} giorni "
                                "usando garmin_sync_now(days_back=" + str(days_arg) + ") e riporta sinteticamente "
                                "l'esito e gli indicatori PMC/HRV aggiornati (testo semplice senza Markdown)."
                            ),
                            context_files="garmin_data/_INDEX.md",
                            tool_groups="garmin",
                        )
                        send_message(chat_id, ack, thread_id=thread_id)
                    continue

                if user_text.startswith("/locale"):
                    parts_cmd = user_text.split(maxsplit=1)
                    if len(parts_cmd) == 1:
                        cur = get_ai_mode()
                        llama_txt = "online" if is_llama_ready(timeout=2.0) else "offline/in caricamento"
                        busy = get_busy_worker_task()
                        busy_txt = f"occupato (#{busy['id']})" if busy else "libero"
                        mm_txt = "attiva" if is_mmproj_available() else "non configurata"
                        wh_txt = "attiva" if is_whisper_available() else "non configurata"
                        send_message(
                            chat_id,
                            f"MODALITA AI CAMERIERE\n\n"
                            f"• Modalità attuale: {cur}\n"
                            f"• llama-server: {llama_txt} | slot: {busy_txt}\n"
                            f"• Visione locale (mmproj): {mm_txt}\n"
                            f"• Voce locale (whisper.cpp): {wh_txt}\n\n"
                            f"Uso: /locale auto | /locale on | /locale off",
                            thread_id=thread_id,
                        )
                    else:
                        arg_mode = parts_cmd[1].strip().lower()
                        try:
                            saved = set_ai_mode(arg_mode)
                            desc_map = {
                                "auto": "Gemini Cloud primario + paracadute automatico su AI locale.",
                                "on": "Risposte forzate sul motore AI locale (127.0.0.1:8080).",
                                "off": "Solo Gemini Cloud (nessun fallback locale).",
                            }
                            send_message(
                                chat_id,
                                f"Modalità AI aggiornata: {saved}\n{desc_map[saved]}",
                                thread_id=thread_id,
                            )
                        except ValueError as ve:
                            send_message(chat_id, f"Errore: {ve}", thread_id=thread_id)
                    continue

                if user_text.startswith("/skills"):
                    from skill_manager import handle_skills_command
                    parts_sk = user_text.split(maxsplit=1)
                    arg_sk = parts_sk[1].strip() if len(parts_sk) > 1 else ""
                    send_message(chat_id, handle_skills_command(arg_sk), thread_id=thread_id)
                    continue

                if user_text.startswith("/capture"):
                    from capture_router import route_capture
                    parts_cap = user_text.split(maxsplit=1)
                    raw_cap = parts_cap[1].strip() if len(parts_cap) > 1 else ""
                    if not raw_cap:
                        send_message(chat_id, "Uso: /capture <testo rapido da smistare in note, task ed eventi>", thread_id=thread_id)
                    else:
                        cap_res = route_capture(raw_cap, vault_dir=REPO_DIR)
                        send_message(chat_id, cap_res["receipt"], thread_id=thread_id)
                    continue

                if user_text.startswith("/tasks"):
                    import reminders
                    parts_tk = user_text.split(maxsplit=1)
                    arg_tk = parts_tk[1].strip() if len(parts_tk) > 1 else ""
                    if arg_tk.lower().startswith("done "):
                        res_done = reminders.mark_task_done(REPO_DIR, arg_tk[5:].strip())
                        send_message(chat_id, res_done["message"], thread_id=thread_id)
                    else:
                        buckets = reminders.scan_open_tasks(REPO_DIR, upcoming_days=7)
                        msg_tk = reminders.format_reminders_message(buckets, include_undated=True)
                        send_message(
                            chat_id,
                            msg_tk or "Nessun task aperto trovato nel vault.",
                            thread_id=thread_id,
                        )
                    continue

                if user_text.startswith("/daily"):
                    import daily_notes
                    parts_dn = user_text.split(maxsplit=1)
                    arg_dn = parts_dn[1].strip() if len(parts_dn) > 1 else ""
                    if arg_dn:
                        p_dn = daily_notes.append_to_daily_note(REPO_DIR, arg_dn)
                        send_message(chat_id, f"Aggiunto alla daily note Daily/{p_dn.name}.", thread_id=thread_id)
                    else:
                        dn_info = daily_notes.ensure_daily_note(REPO_DIR, rollover_tasks=True)
                        p_dn = dn_info["path"]
                        preview = p_dn.read_text(encoding="utf-8", errors="replace")[:3500]
                        send_message(chat_id, preview, thread_id=thread_id)
                    continue

                if user_text.startswith("/audit"):
                    import auditor
                    aud_res = auditor.run_vault_audit(REPO_DIR, stale_days=14)
                    send_message(chat_id, aud_res["summary"], thread_id=thread_id)
                    continue

                if user_text.startswith("/dedupe"):
                    import deduplicator
                    ded_res = deduplicator.deduplicate_inbox(REPO_DIR, commit_git=True)
                    send_message(
                        chat_id,
                        f"DEDUPLICAZIONE INBOX\n"
                        f"• Duplicati trovati: {ded_res['scanned']}\n"
                        f"• Note unite in Archive/Merged/: {len(ded_res['merged'])}\n"
                        f"• Commit Git: {'sì' if ded_res['committed'] else 'no'}",
                        thread_id=thread_id,
                    )
                    continue

                if user_text.startswith("/review"):
                    import weekly_review
                    rev_res = weekly_review.generate_weekly_review(REPO_DIR)
                    send_message(chat_id, rev_res["summary"], thread_id=thread_id)
                    continue

                if user_text.startswith("/flashback"):
                    import resurfacer
                    rf_res = resurfacer.run_resurfacer(REPO_DIR, min_age_days=30, top_k=3)
                    send_message(
                        chat_id,
                        rf_res["message"] or "Nessun flashback contestuale trovato (servono note >=30 giorni).",
                        thread_id=thread_id,
                    )
                    continue

                if user_text.startswith("/evolve"):
                    import feature_proposer
                    import self_improver
                    parts_ev = user_text.split(maxsplit=1)
                    sub_ev = parts_ev[1].strip().lower() if len(parts_ev) > 1 else "status"
                    if sub_ev == "now":
                        ack = enqueue_system_task(
                            title="Ciclo auto-miglioramento (manual)",
                            instructions="Esegui subito un ciclo di auto-miglioramento prompt/codice/automazioni (solo Qwen locale).",
                            tool_groups="self_improve",
                            notify_on_complete=True,
                        )
                        send_message(chat_id, ack, thread_id=thread_id)
                    elif sub_ev == "proposals":
                        pending = feature_proposer.list_feature_proposals(status="pending")
                        if not pending:
                            send_message(chat_id, "Nessuna proposta di nuova feature in attesa.", thread_id=thread_id)
                        else:
                            lines = [f"PROPOSTE NUOVE FEATURE ({len(pending)}):"]
                            for p in pending:
                                lines.append(f"- [{p['id']}] {p['title']} ({p.get('target_file', '')})")
                            send_message(chat_id, "\n".join(lines), thread_id=thread_id)
                    else:
                        send_message(chat_id, self_improver.format_status(), thread_id=thread_id)
                    continue

                if user_text.startswith("/coda"):
                    if "clear" in user_text.lower():
                        removed = clear_pending_tasks()
                        send_message(chat_id, f"🧹 Rimossi {removed} task in attesa dalla coda del Cuoco.", thread_id=thread_id)
                    else:
                        send_message(chat_id, f"📋 STATO CODA CUOCO AI LOCALE\n\n{check_local_queue()}", thread_id=thread_id)
                    continue

                if user_text.startswith("/clear"):
                    TOPIC_HISTORY.pop((chat_id, thread_id), None)
                    send_message(chat_id, "🧹 Memoria breve di questo canale azzerata.", thread_id=thread_id)
                    continue
                    
                if user_text.startswith("/aggiorna"):
                    handle_aggiorna_command(chat_id, thread_id, sender_id)
                    continue

                if user_text.startswith("/undo"):
                    try:
                        info = prepare_undo()
                        files_list = "\n".join(f"  - {f}" for f in info["files"])
                        summary = (
                            "⚠️ CONFERMA ANNULLAMENTO ULTIMA MODIFICA (/undo)\n\n"
                            f"• Commit: {info['hash']} — {info['subject']}\n"
                            f"• File coinvolti:\n{files_list}"
                        )
                        queue_confirmation("git_undo", {}, summary, chat_id, thread_id)
                    except Exception as e:
                        send_message(chat_id, f"❌ Impossibile eseguire /undo: {e}", thread_id=thread_id)
                    continue

                try:
                    send_typing(chat_id, thread_id)
                    attachment_parts, media_ctx = process_attachments(message)

                    # Guaranteed response path for incoming voice/audio/video_note messages
                    if (message.get("voice") or message.get("audio") or message.get("video_note")) and media_ctx.get("audios"):
                        reply = handle_voice_message(user_text, attachment_parts, media_ctx, chat_id, thread_id)
                        send_message(chat_id, reply, thread_id=thread_id)
                        continue

                    # Lightweight corrective reply detector -> queue rule distillation for local_worker.py
                    if user_text:
                        try:
                            from user_rules import is_corrective_message
                            if is_corrective_message(user_text):
                                try:
                                    import telemetry
                                    telemetry.log_correction(user_text)
                                except Exception:
                                    pass
                                dedupe_hash = hashlib.sha256(user_text.strip().lower().encode("utf-8")).hexdigest()[:12]
                                enqueue_system_task(
                                    title="Aggiorna regola utente",
                                    instructions=user_text,
                                    tool_groups="user_rule",
                                    notify_on_complete=False,
                                    dedupe_key=f"user_rule_{dedupe_hash}",
                                )
                        except Exception:
                            pass

                    if not user_text and not attachment_parts:
                        continue

                    reply = run_agent_turn(user_text, attachment_parts, chat_id, thread_id, media_ctx=media_ctx)
                    send_message(chat_id, reply, thread_id=thread_id)
                except Exception as msg_exc:
                    logger.exception(f"Errore elaborazione messaggio ({type(msg_exc).__name__})")
                    send_message(
                        chat_id,
                        f"Si è verificato un errore durante l'elaborazione del messaggio ({type(msg_exc).__name__}). Riprova tra poco.",
                        thread_id=thread_id,
                    )

        except Exception as e:
            logger.error(f"Errore nel loop principale: {type(e).__name__}")
            time.sleep(5)


if __name__ == "__main__":
    main()
