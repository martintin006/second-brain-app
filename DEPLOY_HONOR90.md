# Guida Deploy su HONOR 90 (Termux ARM64 / Python 3.14)

Questa guida copre il deploy completo del sistema unificato **Heartbeat H24 (Priorità 1)** + **Garmin Connect & GoldenCheetah (Priorità 2)** su **HONOR 90** (`u0_a247@192.168.1.76`, porta SSH `8022`).

---

## 1. Riepilogo File Nuovi e Modificati

### Nuovi file creati
- `heartbeat.py` — Entrypoint unico invocato da `crond` ogni 30 minuti (`--force`, `--only`, `--dry-run`, `--status`, `--pause`, `--resume`).
- `brain/heartbeat.py` — Motore Heartbeat unificato (lock atomico, finestre anti-jitter, silenzio notturno, log rotate copytruncate, indici, pre-filtro diurno, taint tracking, hook `collect_fitness_signals()`).
- `garmin_auth_setup.py` — Setup interattivo una-tantum autenticazione Garmin Connect (incluso MFA) con token salvati in `~/second-brain-config/garmin_tokens/` (`chmod 700`/`0600`).
- `garmin_sync.py` — CLI standalone per sync recente, backfill storico cronologico 5 anni (`--backfill --years 5`) e `--recompute-pmc`.
- `brain/garmin_tools.py` — Client Garmin Connect, motore matematico GoldenCheetah (TSS/BikeScore, Banister TRIMP/hrTSS, CTL τ=42, ATL τ=7, TSB, Ramp7, ACWR, HRV baseline 28g/SWC/CV7), soglie silenzio/allerta Topic `151`, scrittura idempotente `garmin_data/` e tool gruppo `"garmin"`.
- `requirements.txt` — Dipendenze Python core + `garminconnect>=0.3.0`.
- `tests/test_heartbeat.py` — Suite test offline completa Heartbeat.
- `tests/test_garmin.py` — Suite test offline completa Garmin & GoldenCheetah.

### File esistenti modificati
- `brain/config.py` — Nuovi percorsi `CONFIG_DIR`, variabili fisiologiche `.env` opzionali, `register_secret()`, fallback `BRIEF_* -> WORKER_*` (Topic `151`), `setup_logger(..., log_file=...)`.
- `brain/security.py` — `atomic_write_text()`, protezione `HEARTBEAT.md`, permessi `0700`/`0600` anche su `heartbeat_state.json`, `garmin_backfill_state.json`, `garmin_pmc_cache.json` e `garmin_tokens/`.
- `brain/queue_tools.py` — `enqueue_system_task(..., notify_on_complete, tainted_source, dedupe_key)` per silenzio e taint tracking sicuri; gruppo `'garmin'` documentato.
- `brain/hybrid_search.py` — Esclusione di `garmin_data/` dagli embedding REST e delle schede singole `activities/YYYY/*.md` da FTS5.
- `brain/memory_tools.py` — Protezione deterministica contro scrittura/eliminazione LLM in `garmin_data/` e blocco scrittura su `HEARTBEAT.md`.
- `brain/registry.py` — Registrati `garmin_sync_now`, `garmin_get_status`, `garmin_get_period_summary`, `garmin_get_activity_detail` (`GARMIN_TOOL_NAMES`).
- `brain/local_llm.py` — Aggiunto `garmin_get_status` ai tool locali del Cameriere.
- `bot.py` — Nuovi comandi `/heartbeat` (`status`, `now`, `pause`, `resume`) e `/garmin` (`status` istantaneo read-only, oppure enqueue sync al Cuoco).
- `local_worker.py` — Gruppo tool `"garmin"`, propagazione `tainted_source`, gestione `notify_on_complete=False` / regola `SILENZIO`.
- `nightly_tidy.py`, `morning_brief.py`, `weekly_backup.py` — Convertiti in thin wrapper retrocompatibili verso `brain/heartbeat.py` (`weekly_backup.py` esclude anche `garmin_data/`).
- `SYSTEM_PROMPT.md` e `SYSTEM_PROMPT_UPDATED.md` — Integrato il blocco unificato Heartbeat + Garmin/GoldenCheetah.

---

## 2. Variabili Opzionali per `~/second-brain-config/.env`

Tutte hanno **fallback sicuri**: il sistema parte anche senza aggiungerne nessuna.

```env
# Topic dedicato per briefing e allerte proattive (già presenti)
WORKER_CHAT_ID=-1005879650921
WORKER_THREAD_ID=151

# Parametri fisiologici opzionali GoldenCheetah
ATHLETE_CP_W=
ATHLETE_LTHR=
ATHLETE_MAX_HR=190
ATHLETE_REST_HR=55
ATHLETE_SEX=M
GARMIN_BACKFILL_YEARS=5

# Rotazione log automatica (default 5 MB)
LOG_ROTATE_MAX_BYTES=5242880
```

*(Tutte le variabili precedenti per Gmail, Briefing, Alert termici, Sandbox, Drive Backup, `mmproj` e `whisper.cpp` restano supportate.)*

---

## 3. Comandi `scp -P 8022` da PowerShell Windows

```powershell
# 1. File Python principali e docs (root)
scp -P 8022 `
  C:\Progetti\second-brain-app\bot.py `
  C:\Progetti\second-brain-app\local_worker.py `
  C:\Progetti\second-brain-app\heartbeat.py `
  C:\Progetti\second-brain-app\garmin_auth_setup.py `
  C:\Progetti\second-brain-app\garmin_sync.py `
  C:\Progetti\second-brain-app\nightly_tidy.py `
  C:\Progetti\second-brain-app\morning_brief.py `
  C:\Progetti\second-brain-app\weekly_backup.py `
  C:\Progetti\second-brain-app\requirements.txt `
  C:\Progetti\second-brain-app\SYSTEM_PROMPT.md `
  C:\Progetti\second-brain-app\SYSTEM_PROMPT_UPDATED.md `
  C:\Progetti\second-brain-app\DEPLOY_HONOR90.md `
  u0_a247@192.168.1.76:~/second-brain-app/

# 2. Tutti i moduli del package brain/
scp -P 8022 `
  C:\Progetti\second-brain-app\brain\*.py `
  u0_a247@192.168.1.76:~/second-brain-app/brain/

# 3. Suite di test offline
ssh -p 8022 u0_a247@192.168.1.76 "mkdir -p ~/second-brain-app/tests"
scp -P 8022 `
  C:\Progetti\second-brain-app\tests\*.py `
  u0_a247@192.168.1.76:~/second-brain-app/tests/

# 4. Aggiorna SYSTEM_PROMPT.md nel vault Obsidian
scp -P 8022 C:\Progetti\second-brain-app\SYSTEM_PROMPT.md u0_a247@192.168.1.76:~/storage/shared/SecondBrain/SYSTEM_PROMPT.md
```

---

## 4. Escludere `garmin_data/` da Git nel Vault

Su HONOR 90 (via SSH):

```bash
grep -qxF "garmin_data/" ~/storage/shared/SecondBrain/.gitignore 2>/dev/null || echo "garmin_data/" >> ~/storage/shared/SecondBrain/.gitignore
```

---

## 5. Installazione `garminconnect` & Autenticazione Garmin (`garmin_auth_setup.py`)

> **Nota importante su `garminconnect >= 0.3.x` e `curl_cffi` su Termux ARM64:**
> Le versioni recenti di `python-garminconnect` usano `curl_cffi` per superare il WAF Cloudflare di Garmin al login iniziale. Su Android Termux non esistono wheel precompilati ARM64-Android per `curl_cffi`. Hai due percorsi:

### Percorso A (Consigliato — zero compilazione su HONOR 90)
1. Su **PC Windows**:
   ```powershell
   pip install garminconnect python-dotenv
   python C:\Progetti\second-brain-app\garmin_auth_setup.py
   ```
   Inserisci email, password (non salvata) ed eventuale codice MFA.
2. Copia in sicurezza i token su HONOR 90:
   ```powershell
   ssh -p 8022 u0_a247@192.168.1.76 "mkdir -p ~/second-brain-config/garmin_tokens && chmod 700 ~/second-brain-config ~/second-brain-config/garmin_tokens"
   scp -P 8022 $HOME\second-brain-config\garmin_tokens\* u0_a247@192.168.1.76:~/second-brain-config/garmin_tokens/
   ssh -p 8022 u0_a247@192.168.1.76 "chmod 600 ~/second-brain-config/garmin_tokens/*"
   ```
3. Su **Termux**: installa `garminconnect` nel `.venv`:
   ```bash
   ~/second-brain-app/.venv/bin/pip install garminconnect
   ```

### Percorso B (Compilazione nativa su Termux)
```bash
pkg update -y
pkg install -y clang make python libcurl libandroid-support git
~/second-brain-app/.venv/bin/pip install --upgrade pip
~/second-brain-app/.venv/bin/pip install curl-cffi garminconnect
~/second-brain-app/.venv/bin/python ~/second-brain-app/garmin_auth_setup.py
```

Verifica token salvati:
```bash
~/second-brain-app/.venv/bin/python ~/second-brain-app/garmin_auth_setup.py --verify
```

---

## 6. Unica Riga `crontab` su Termux

`crontab -e` **non** modifica nulla da solo (apre l'editor manuale). Puoi aggiornare il crontab in uno di questi due modi:

### Opzione A — Comando automatico idempotente (rimuove le 3 vecchie righe e imposta `heartbeat.py`)
```bash
(crontab -l 2>/dev/null | grep -vE 'nightly_tidy\.py|morning_brief\.py|weekly_backup\.py|heartbeat\.py'; echo '*/30 * * * * PATH=/data/data/com.termux/files/usr/bin:/bin:/usr/bin /data/data/com.termux/files/home/second-brain-app/.venv/bin/python /data/data/com.termux/files/home/second-brain-app/heartbeat.py >> /data/data/com.termux/files/home/second-brain-config/heartbeat.log 2>&1') | crontab -
```

### Opzione B — Manuale con `crontab -e`
Apri `crontab -e`, rimuovi le 3 vecchie righe (`nightly_tidy.py`, `morning_brief.py`, `weekly_backup.py`) e lascia solo questa riga:

```cron
*/30 * * * * PATH=/data/data/com.termux/files/usr/bin:/bin:/usr/bin /data/data/com.termux/files/home/second-brain-app/.venv/bin/python /data/data/com.termux/files/home/second-brain-app/heartbeat.py >> /data/data/com.termux/files/home/second-brain-config/heartbeat.log 2>&1
```

Verifica con `crontab -l` che `crond` sia attivo e che ci sia una sola riga per `heartbeat.py`.

---

## 7. Verifica, Riavvio Servizi e Backfill Storico 5 Anni

```bash
ssh -p 8022 u0_a247@192.168.1.76
cd ~/second-brain-app
VENV_PY=~/second-brain-app/.venv/bin/python

# 1. Controllo sintassi e suite test offline
$VENV_PY -m py_compile *.py brain/*.py
$VENV_PY -m unittest discover -s tests -v

# 2. Test manuale singole fasi Heartbeat (senza attendere le finestre orarie)
$VENV_PY heartbeat.py --status
$VENV_PY heartbeat.py --only morning_brief --force
$VENV_PY heartbeat.py --only nightly_tidy --force

# 3. Riavvia bot.py e local_worker.py (secondo il tuo ~/.termux/boot/start-second-brain.sh)
#    Poi su Telegram prova: /heartbeat, /heartbeat pause, /heartbeat resume, /garmin status, /garmin

# 4. Backfill storico completo 5 anni (riprendibile in caso di interruzione)
$VENV_PY garmin_sync.py --backfill --years 5 --dry-run
$VENV_PY garmin_sync.py --backfill --years 5
```

---

## 8. Note Google Drive, Visione (`mmproj`) e Voce (`whisper.cpp`)

- **Google Drive Backup:** `weekly_backup.py` mantiene la gestione `drive.file` / 403 `insufficientPermissions` e ora **esclude anche `garmin_data/`** (già sincronizzata via Syncthing) e girerà in silenzio la domenica tra le `02:30` e le `04:30`.
- **Visione locale (`mmproj`) e voce (`whisper.cpp`):** invariati; configura `LLAMA_MMPROJ_PATH` (con `-c 4096`) o compila `whisper.cpp` solo se desideri media offline.
