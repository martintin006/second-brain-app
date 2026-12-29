import base64
import io
import os
from email.message import EmailMessage
from pathlib import Path
from typing import Optional
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
from pypdf import PdfReader
from brain.config import CONFIG_DIR, DRY_RUN, MAX_DRIVE_CHARS, MAX_EMAIL_CHARS, TOKEN_PATH
from brain.security import secure_write_text, wrap_untrusted

SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/drive.readonly",
]


class GoogleTokenExpiredError(Exception):
    """Sollevata quando il token OAuth di Google non è più valido o revocato."""


def _get_gmail_accounts() -> dict[str, Path]:
    raw = os.getenv("GMAIL_ACCOUNTS", "").strip()
    accounts: dict[str, Path] = {}
    if raw:
        for item in raw.split(","):
            if ":" in item:
                alias, fname = item.split(":", 1)
                alias_clean = alias.strip().upper()
                fname_clean = fname.strip()
                if alias_clean and fname_clean:
                    accounts[alias_clean] = CONFIG_DIR / fname_clean
    if not accounts:
        accounts["PRINCIPALE"] = TOKEN_PATH
    return accounts


def _resolve_account(account: Optional[str] = None) -> tuple[str, Path]:
    accounts = _get_gmail_accounts()
    default_alias = next(iter(accounts.keys()))
    if not account or not account.strip():
        return default_alias, accounts[default_alias]
    key = account.strip().upper()
    if key not in accounts:
        valid = ", ".join(accounts.keys())
        raise ValueError(f"Account Gmail '{account}' non configurato. Account disponibili: {valid}")
    return key, accounts[key]


def get_google_creds(account: Optional[str] = None) -> Credentials:
    alias, token_path = _resolve_account(account)
    if not token_path.exists():
        raise GoogleTokenExpiredError(f"File token mancante per account {alias} in {token_path}")
    try:
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            secure_write_text(token_path, creds.to_json())
        if not creds.valid:
            raise GoogleTokenExpiredError(f"Credenziali Google non valide o scadute per account {alias}.")
        return creds
    except RefreshError as e:
        raise GoogleTokenExpiredError(f"Refresh token Google scaduto o revocato per account {alias}: {e}") from e


def search_emails(query: str, max_results: int = 8, account: str = "PRINCIPALE") -> str:
    """Cerca email su Gmail (account: 'PRINCIPALE', 'UNI', 'PMST' oppure 'ALL' per cercarle tutte)."""
    accounts = _get_gmail_accounts()
    if account and account.strip().upper() == "ALL":
        targets = list(accounts.keys())
        per_acc_limit = max(1, min(int(max_results), 8))
    else:
        alias, _ = _resolve_account(account)
        targets = [alias]
        per_acc_limit = max(1, min(int(max_results), 15))

    lines = []
    for acc in targets:
        service = build("gmail", "v1", credentials=get_google_creds(acc))
        res = service.users().messages().list(userId="me", q=query, maxResults=per_acc_limit).execute()
        for m in res.get("messages", []):
            meta = service.users().messages().get(
                userId="me",
                id=m["id"],
                format="metadata",
                metadataHeaders=["From", "Subject", "Date"],
            ).execute()
            hdrs = {h["name"]: h["value"] for h in meta.get("payload", {}).get("headers", [])}
            lines.append(
                f"- [Account: {acc}] ID: {m['id']} | Data: {hdrs.get('Date', '')} | "
                f"Da: {hdrs.get('From', '')} | Oggetto: {hdrs.get('Subject', '')} | Estratto: {meta.get('snippet', '')}"
            )
    if not lines:
        return f"Nessuna email trovata per la query (account: {', '.join(targets)})."
    return wrap_untrusted("\n".join(lines))


def _extract_email_body(payload: dict) -> str:
    if payload.get("body", {}).get("data"):
        return base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", errors="replace")
    for part in payload.get("parts", []):
        if part.get("mimeType") == "text/plain" and part.get("body", {}).get("data"):
            return base64.urlsafe_b64decode(part["body"]["data"]).decode("utf-8", errors="replace")
    for part in payload.get("parts", []):
        nested = _extract_email_body(part)
        if nested:
            return nested
    return ""


def read_email(message_id: str, account: str = "PRINCIPALE") -> str:
    """Legge intestazioni e corpo testuale completo di un'email dato message_id e account ('PRINCIPALE', 'UNI', 'PMST')."""
    alias, _ = _resolve_account(account)
    service = build("gmail", "v1", credentials=get_google_creds(alias))
    msg = service.users().messages().get(userId="me", id=message_id, format="full").execute()
    headers = {h["name"]: h["value"] for h in msg.get("payload", {}).get("headers", [])}
    body = _extract_email_body(msg.get("payload", {}))[:MAX_EMAIL_CHARS]
    output = (
        f"Account: {alias}\n"
        f"ID: {message_id}\n"
        f"Da: {headers.get('From', '')}\n"
        f"A: {headers.get('To', '')}\n"
        f"Data: {headers.get('Date', '')}\n"
        f"Oggetto: {headers.get('Subject', '')}\n\n"
        f"Corpo:\n{body}"
    )
    return wrap_untrusted(output)


def list_labels(account: str = "PRINCIPALE") -> str:
    """Elenca tutte le etichette (labels) disponibili nell'account Gmail ('PRINCIPALE', 'UNI', 'PMST')."""
    alias, _ = _resolve_account(account)
    service = build("gmail", "v1", credentials=get_google_creds(alias))
    labels = service.users().labels().list(userId="me").execute().get("labels", [])
    return f"Etichette Gmail ({alias}):\n" + "\n".join(f"- {lb['name']} (ID: {lb['id']})" for lb in labels)


def organize_email(
    message_id: str,
    add_label_ids: Optional[list[str]] = None,
    remove_label_ids: Optional[list[str]] = None,
    account: str = "PRINCIPALE",
) -> str:
    """Organizza un'email su Gmail ('PRINCIPALE', 'UNI', 'PMST') aggiungendo o rimuovendo etichette."""
    alias, _ = _resolve_account(account)
    if DRY_RUN:
        return (
            f"[DRY-RUN SIMULATO] [{alias}] Aggiornamento etichette email {message_id} "
            f"(+{add_label_ids or []}, -{remove_label_ids or []}) simulato."
        )
    service = build("gmail", "v1", credentials=get_google_creds(alias))
    body = {"addLabelIds": add_label_ids or [], "removeLabelIds": remove_label_ids or []}
    service.users().messages().modify(userId="me", id=message_id, body=body).execute()
    return f"[{alias}] Email {message_id} aggiornata (+{body['addLabelIds']}, -{body['removeLabelIds']})."


def create_draft(to: str, subject: str, body_text: str, account: str = "PRINCIPALE") -> str:
    """Crea una bozza email su Gmail ('PRINCIPALE', 'UNI', 'PMST') senza inviarla."""
    alias, _ = _resolve_account(account)
    if DRY_RUN:
        return f"[DRY-RUN SIMULATO] [{alias}] Creazione bozza Gmail per '{to}' con oggetto '{subject}' simulata."
    service = build("gmail", "v1", credentials=get_google_creds(alias))
    em = EmailMessage()
    em.set_content(body_text)
    em["To"] = to
    em["Subject"] = subject
    raw = base64.urlsafe_b64encode(em.as_bytes()).decode("utf-8")
    draft = service.users().drafts().create(userId="me", body={"message": {"raw": raw}}).execute()
    return f"[{alias}] Bozza creata con successo su Gmail (ID bozza: {draft['id']}) per {to} con oggetto '{subject}'."


def list_events(time_min_iso: str, time_max_iso: str, max_results: int = 20) -> str:
    """Elenca gli eventi del calendario principale in un intervallo ISO 8601 (es. '2026-12-27T00:00:00Z')."""
    service = build("calendar", "v3", credentials=get_google_creds())
    events = (
        service.events()
        .list(
            calendarId="primary",
            timeMin=time_min_iso,
            timeMax=time_max_iso,
            maxResults=max(1, min(int(max_results), 50)),
            singleEvents=True,
            orderBy="startTime",
        )
        .execute()
        .get("items", [])
    )
    if not events:
        return "Nessun evento trovato nell'intervallo richiesto."
    return "\n".join(
        f"- ID: {ev['id']} | {ev.get('start', {}).get('dateTime') or ev.get('start', {}).get('date')} -> "
        f"{ev.get('end', {}).get('dateTime') or ev.get('end', {}).get('date')} | {ev.get('summary', '(Senza titolo)')}"
        for ev in events
    )


def create_event(
    summary: str,
    start_iso: str,
    end_iso: str,
    description: str = "",
    location: str = "",
    attendees: Optional[list[str]] = None,
) -> str:
    """Crea un nuovo evento su Google Calendar (ISO 8601 con fuso orario). Se presenti invitati (email in attendees), richiede conferma."""
    return exec_create_event(summary, start_iso, end_iso, description, location, attendees)


def exec_create_event(
    summary: str,
    start_iso: str,
    end_iso: str,
    description: str = "",
    location: str = "",
    attendees: Optional[list[str]] = None,
) -> str:
    if DRY_RUN:
        return (
            f"[DRY-RUN SIMULATO] Creazione evento '{summary}' ({start_iso} -> {end_iso}), "
            f"luogo='{location}', invitati={attendees or []} simulata."
        )
    service = build("calendar", "v3", credentials=get_google_creds())
    body: dict = {
        "summary": summary,
        "description": description,
        "location": location,
        "start": {"dateTime": start_iso},
        "end": {"dateTime": end_iso},
    }
    if attendees:
        body["attendees"] = [{"email": email.strip()} for email in attendees if email.strip()]
    created = service.events().insert(calendarId="primary", body=body).execute()
    return f"Evento creato: '{created.get('summary')}' ({start_iso}) [ID: {created['id']}]."


def update_event(
    event_id: str,
    summary: Optional[str] = None,
    start_iso: Optional[str] = None,
    end_iso: Optional[str] = None,
    description: Optional[str] = None,
    location: Optional[str] = None,
    attendees: Optional[list[str]] = None,
) -> str:
    """Modifica un evento esistente su Google Calendar dato il suo event_id."""
    return exec_update_event(event_id, summary, start_iso, end_iso, description, location, attendees)


def exec_update_event(
    event_id: str,
    summary: Optional[str] = None,
    start_iso: Optional[str] = None,
    end_iso: Optional[str] = None,
    description: Optional[str] = None,
    location: Optional[str] = None,
    attendees: Optional[list[str]] = None,
) -> str:
    if DRY_RUN:
        return f"[DRY-RUN SIMULATO] Aggiornamento evento ID '{event_id}' (invitati={attendees}) simulato."
    service = build("calendar", "v3", credentials=get_google_creds())
    patch_body: dict = {}
    if summary is not None:
        patch_body["summary"] = summary
    if description is not None:
        patch_body["description"] = description
    if location is not None:
        patch_body["location"] = location
    if start_iso is not None:
        patch_body["start"] = {"dateTime": start_iso}
    if end_iso is not None:
        patch_body["end"] = {"dateTime": end_iso}
    if attendees is not None:
        patch_body["attendees"] = [{"email": email.strip()} for email in attendees if email.strip()]
    updated = service.events().patch(calendarId="primary", eventId=event_id, body=patch_body).execute()
    return f"Evento aggiornato: '{updated.get('summary')}' [ID: {event_id}]."


def delete_event(event_id: str, event_summary: str) -> str:
    """Richiede conferma umana per eliminare un evento da Google Calendar."""
    return "INTERCEPTED"


def exec_delete_event(event_id: str, event_summary: str) -> str:
    if DRY_RUN:
        return f"[DRY-RUN SIMULATO] Eliminazione evento '{event_summary}' (ID: {event_id}) simulata."
    service = build("calendar", "v3", credentials=get_google_creds())
    service.events().delete(calendarId="primary", eventId=event_id).execute()
    return f"Evento '{event_summary}' (ID: {event_id}) eliminato dal calendario."


def search_drive_files(query_name: str, max_results: int = 10) -> str:
    """Cerca file su Google Drive (sola lettura) per nome o parola chiave."""
    service = build("drive", "v3", credentials=get_google_creds())
    safe_q = query_name.replace("'", "\\'")
    q = f"name contains '{safe_q}' and trashed = false"
    files = (
        service.files()
        .list(q=q, pageSize=max(1, min(int(max_results), 20)), fields="files(id, name, mimeType, modifiedTime)")
        .execute()
        .get("files", [])
    )
    if not files:
        return f"Nessun file trovato su Drive per '{query_name}'."
    lines = [
        f"- ID: {f['id']} | Nome: {f['name']} | Tipo: {f['mimeType']} | Modificato: {f.get('modifiedTime', '')}"
        for f in files
    ]
    return wrap_untrusted("\n".join(lines))


def read_drive_file(file_id: str) -> str:
    """Legge ed estrae il contenuto testuale di un file su Google Drive (Docs, Sheets, PDF o testo)."""
    service = build("drive", "v3", credentials=get_google_creds())
    meta = service.files().get(fileId=file_id, fields="id, name, mimeType").execute()
    mime = meta["mimeType"]
    name = meta["name"]

    if mime in {"application/vnd.google-apps.document", "application/vnd.google-apps.presentation"}:
        raw = service.files().export(fileId=file_id, mimeType="text/plain").execute()
        text = raw.decode("utf-8", errors="replace")
    elif mime == "application/vnd.google-apps.spreadsheet":
        raw = service.files().export(fileId=file_id, mimeType="text/csv").execute()
        text = raw.decode("utf-8", errors="replace")
    else:
        buf = io.BytesIO()
        request = service.files().get_media(fileId=file_id)
        downloader = MediaIoBaseDownload(buf, request)
        done = False
        while not done:
            _, done = downloader.next_chunk()
        buf.seek(0)
        if mime == "application/pdf":
            reader = PdfReader(buf)
            text = "\n".join(page.extract_text() or "" for page in reader.pages)
        elif mime.startswith("text/") or mime == "application/json":
            text = buf.read().decode("utf-8", errors="replace")
        else:
            return f"Formato file '{mime}' ({name}) non supportato per l'estrazione testuale."

    if len(text) > MAX_DRIVE_CHARS:
        text = text[:MAX_DRIVE_CHARS] + f"\n\n[... contenuto troncato a {MAX_DRIVE_CHARS} caratteri ...]"
    return wrap_untrusted(f"File Drive: {name} ({mime})\n\n{text}")
