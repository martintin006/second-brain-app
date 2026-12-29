# Guida Attivazione Cronologia Web & Ricerche Google (Zero-Agent)

Questa estensione mantiene **PC Windows (Opera)** e **smartphone personale (Chrome)** completamente privi di script o demoni aggiuntivi: tutto il lavoro di raccolta, filtraggio privacy e distillazione notturna gira sull'**HONOR 90**.

---

## 1. Applicazione Patch e Test (PC Windows → GitHub → HONOR 90)

1. Copia i nuovi file nella cartella del progetto `C:\Progetti\second-brain-app`:
   - `brain/history_tools.py`
   - `history_sync.py`
   - `patch_history_integration.py`
   - `tests/test_history_sync.py`
   - `DEPLOY_HISTORY.md`
2. Esegui una volta lo script di integrazione sicura (crea automaticamente backup `.bak_*` prima di aggiornare `brain/registry.py`, `brain/local_llm.py` e `SYSTEM_PROMPT.md`) e lancia i test unitari:
   ```powershell
   cd C:\Progetti\second-brain-app
   py patch_history_integration.py
   py -m unittest discover -s tests -v
   ```
3. Carica su GitHub e aggiorna l'HONOR 90 tramite il tuo comando Telegram `/aggiorna` (oppure `git pull` via SSH):
   ```powershell
   git add .
   git commit -m "Aggiunta acquisizione cronologia Opera + Google Takeout e tool search_web_history"
   git push
   ```

---

## 2. Nuove Variabili in `~/second-brain-config/.env` (HONOR 90)

Collegati in SSH all'HONOR 90 (`ssh -p 8022 u0_a247@192.168.1.76`) e aggiungi queste 3 variabili in fondo a `~/second-brain-config/.env`:

```env
OPERA_HISTORY_PATH=/data/data/com.termux/files/home/storage/shared/OperaHistorySync/History
TAKEOUT_DRIVE_FOLDER_NAME=Takeout
HISTORY_MAX_DISTILL_URLS=4
```

*(Opzionale: se conosci l'ID esatto della cartella `Takeout` su Google Drive, puoi impostare `TAKEOUT_DRIVE_FOLDER_ID=...` per evitare la ricerca per nome).*

---

## 3. Sincronizzazione Opera (PC Windows → HONOR 90 via Syncthing già attivo)

Non serve installare alcun programma extra su Windows: usiamo **Syncthing** già attivo sul tuo PC.

1. Sul **PC Windows**, apri l'interfaccia web di Syncthing (`http://127.0.0.1:8384`) → **Aggiungi cartella**:
   - **Etichetta cartella:** `OperaHistorySync`
   - **ID cartella:** `opera-history-sync`
   - **Percorso cartella:** `C:\Users\<TUO_UTENTE>\AppData\Roaming\Opera Software\Opera Stable`
   - Nella scheda **Avanzate → Tipo cartella**, imposta **Solo invio (Send Only)**.
   - Nella scheda **Schemi ignorati (Ignore Patterns)**, incolla questo filtro tassativo affinché Syncthing copi **esclusivamente** il file `History` (ignorando password, cookie, cache ed estensioni):
     ```gitignore
     !/History
     *
     ```
   - Condividi la cartella con il dispositivo **HONOR 90**.
2. Sull'**HONOR 90**, apri **Syncthing-Fork**, accetta la cartella `opera-history-sync` impostando:
   - **Percorso locale:** `/storage/emulated/0/OperaHistorySync`
   - **Tipo cartella:** **Solo ricezione (Receive Only)**

---

## 4. Google Takeout Programmato su Drive (Ricerche Google + Chrome Android)

Per catturare automaticamente sia tutte le **ricerche Google** (fatte da loggato su Opera PC e Chrome Android) sia le **pagine visitate su Chrome Android** senza tenere app aperte sul telefono:

1. Assicurati che su **Chrome Android** (smartphone personale) sia attiva la sincronizzazione della cronologia con il tuo account Google.
2. Vai su [takeout.google.com](https://takeout.google.com/) dal browser e clicca **Deseleziona tutto**.
3. Seleziona **esclusivamente** queste due voci:
   - **Chrome** → clicca *Tutti i dati di Chrome inclusi* e lascia selezionato solo **Cronologia** (`History`).
   - **Le mie attività** (*My Activity*) → clicca *Tutti i dati delle attività inclusi* e seleziona solo **Ricerca** (`Search`); clicca su *Formati multipli* e imposta **JSON** per le attività.
4. Clicca **Passaggio successivo**:
   - **Destinazione:** *Aggiungi a Drive* (crea automaticamente la cartella `Takeout` su Google Drive, già leggibile dal server tramite `drive.readonly`).
   - **Frequenza:** *Esporta ogni 2 mesi per 1 anno* (oppure esportazione singola quando vuoi aggiornare lo storico cloud).
   - **Tipo e dimensione file:** `.zip` (2 GB).
5. Clicca **Crea esportazione**. Ogni volta che Google deposita un nuovo `.zip` nella cartella `Takeout` di Drive, l'HONOR 90 lo scaricherà ed estrarrà una sola volta.

---

## 5. Attivazione Job Notturno in `crontab` (`02:15`) e Collaudo

Sull'**HONOR 90** (via SSH), aggiungi l'esecuzione notturna alle **02:15** (prima del Garmin delle `02:45` e di `nightly_tidy.py` delle `03:00`):

```bash
(
  crontab -l 2>/dev/null | grep -v "history_sync.py"
  echo '15 2 * * * PATH=/data/data/com.termux/files/usr/bin:/bin:/usr/bin /data/data/com.termux/files/home/second-brain-app/.venv/bin/python /data/data/com.termux/files/home/second-brain-app/history_sync.py >> /data/data/com.termux/files/home/second-brain-config/history_sync.log 2>&1'
) | crontab -
crontab -l
```

### Collaudo immediato
1. Esegui una prima sincronizzazione manuale in SSH per popolare subito lo storico esistente:
   ```bash
   ~/second-brain-app/.venv/bin/python ~/second-brain-app/history_sync.py
   cat ~/second-brain-config/history_sync.log
   ```
2. Controlla su Obsidian (o via SSH in `~/storage/shared/SecondBrain/web_history/`) i file `YYYY-MM.md` generati.
3. Su Telegram chiedi al bot: *"Tirami fuori quella pagina che avevo cercato su..."* e verifica che risponda usando `search_web_history`.