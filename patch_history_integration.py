"""
Test unitari per `brain/history_tools.py` e `history_sync.py`.
Verifica conversione timestamp Opera/Chrome/Takeout, blacklist privacy/SSRF,
pulizia URL, deduplicazione, scrittura tabellare `web_history/YYYY-MM.md`,
aggiornamento `INDEX.md` e ricerca tramite `search_web_history`.
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from brain.history_tools import (
    clean_and_validate_url,
    extract_entries_from_takeout_zip,
    parse_takeout_chrome_history_json,
    parse_takeout_search_html,
    parse_takeout_search_json,
    read_opera_history,
    search_web_history,
    select_urls_for_distillation,
    sync_history,
    webkit_to_rome,
)

ROME = ZoneInfo("Europe/Rome")


def _to_webkit_us(dt: datetime) -> int:
    epoch = datetime(1601, 1, 1, tzinfo=timezone.utc)
    delta = dt.astimezone(timezone.utc) - epoch
    return int(delta.total_seconds() * 1_000_000)


class TestHistorySync(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo_dir = self.root / "SecondBrain"
        self.config_dir = self.root / "second-brain-config"
        self.repo_dir.mkdir(parents=True)
        self.config_dir.mkdir(parents=True)

        (self.repo_dir / "INDEX.md").write_text(
            "# Indice del Secondo Cervello\n\n"
            "- `SYSTEM_PROMPT.md` — Regole operative.\n"
            "- `INDEX.md` — Mappa aggiornata.\n"
            "- `progetti/ciclismo.md` — Allenamento ciclismo potenza e garmin.\n",
            encoding="utf-8",
        )

        self._old_env = {
            k: os.environ.get(k)
            for k in ("REPO_DIR", "CONFIG_DIR", "OPERA_HISTORY_PATH", "TAKEOUT_DRIVE_FOLDER_NAME")
        }
        os.environ["REPO_DIR"] = str(self.repo_dir)
        os.environ["CONFIG_DIR"] = str(self.config_dir)
        os.environ["OPERA_HISTORY_PATH"] = str(self.root / "OperaSync" / "History")
        os.environ["TAKEOUT_DRIVE_FOLDER_NAME"] = "Takeout"

    def tearDown(self) -> None:
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def test_webkit_timestamp_conversion(self) -> None:
        dt_utc = datetime(2026, 12, 29, 17, 42, 0, tzinfo=timezone.utc)
        w_us = _to_webkit_us(dt_utc)
        converted = webkit_to_rome(w_us)
        self.assertIsNotNone(converted)
        assert converted is not None
        self.assertEqual(converted.strftime("%Y-%m-%d %H:%M"), "2026-12-29 18:42")
        self.assertIsNone(webkit_to_rome(0))

    def test_url_sanitization_and_privacy_blacklist(self) -> None:
        # 1. Rimozione tracking mantenendo parametri utili
        kind, clean_u, _ = clean_and_validate_url(
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ&utm_source=share&fbclid=xyz123"
        )
        self.assertEqual(kind, "visit")
        self.assertEqual(clean_u, "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

        # 2. Unwrap Google redirect /url?q=...
        kind2, clean_u2, _ = clean_and_validate_url(
            "https://www.google.com/url?q=https%3A%2F%2Fdocs.python.org%2F3%2Flibrary%2Fsqlite3.html&sa=U&ved=2ah"
        )
        self.assertEqual(kind2, "visit")
        self.assertEqual(clean_u2, "https://docs.python.org/3/library/sqlite3.html")

        # 3. Google /search?q=... diventa ricerca pulita
        kind3, clean_u3, q3 = clean_and_validate_url(
            "https://www.google.com/search?q=llama.cpp+qwen+function+calling&rlz=1C1&oq=llama"
        )
        self.assertEqual(kind3, "search")
        self.assertEqual(clean_u3, "-")
        self.assertEqual(q3, "llama.cpp qwen function calling")

        # 4. Blacklist banche, webmail, auth, token e rete locale (SSRF)
        blocked_samples = [
            "https://www.intesasanpaolo.com/it/persone-e-famiglie.html",
            "https://mail.google.com/mail/u/0/#inbox",
            "https://esempio.it/login?next=/dashboard",
            "https://esempio.it/callback?access_token=secret123",
            "http://192.168.1.76:8080/v1/chat/completions",
            "http://localhost:8000/admin",
            "chrome://settings/passwords",
            "opera://history",
        ]
        for bad in blocked_samples:
            b_kind, _, _ = clean_and_validate_url(bad)
            self.assertEqual(b_kind, "blocked", f"Doveva essere bloccato: {bad}")

    def test_opera_sqlite_reader(self) -> None:
        opera_dir = self.root / "OperaSync"
        opera_dir.mkdir(parents=True)
        db_file = opera_dir / "History"

        conn = sqlite3.connect(db_file)
        cur = conn.cursor()
        cur.execute(
            "CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT, title TEXT, visit_count INTEGER, last_visit_time INTEGER)"
        )
        cur.execute(
            "CREATE TABLE visits (id INTEGER PRIMARY KEY, url INTEGER, visit_time INTEGER, visit_duration INTEGER)"
        )

        dt1 = datetime(2026, 12, 29, 17, 40, 0, tzinfo=timezone.utc)
        dt2 = datetime(2026, 12, 29, 17, 42, 0, tzinfo=timezone.utc)
        dt3 = datetime(2026, 12, 29, 17, 45, 0, tzinfo=timezone.utc)

        cur.executemany(
            "INSERT INTO urls (id, url, title, visit_count, last_visit_time) VALUES (?, ?, ?, ?, ?)",
            [
                (1, "https://www.google.com/search?q=sqlite+wal+mode", "sqlite wal mode - Cerca con Google", 1, _to_webkit_us(dt1)),
                (2, "https://www.sqlite.org/wal.html?utm_campaign=test", "Write-Ahead Logging", 2, _to_webkit_us(dt2)),
                (3, "https://www.finecobank.com/it/public/", "Fineco Bank", 1, _to_webkit_us(dt3)),
            ],
        )
        cur.executemany(
            "INSERT INTO visits (id, url, visit_time, visit_duration) VALUES (?, ?, ?, ?)",
            [
                (10, 1, _to_webkit_us(dt1), 5_000_000),
                (11, 2, _to_webkit_us(dt2), 95_000_000),
                (12, 3, _to_webkit_us(dt3), 30_000_000),
            ],
        )
        conn.commit()
        conn.close()

        entries, max_us = read_opera_history(db_file, min_webkit_us=0)
        self.assertEqual(len(entries), 2)
        self.assertGreater(max_us, 0)
        self.assertEqual(entries[0].kind, "Ricerca")
        self.assertEqual(entries[0].title_or_query, "sqlite wal mode")
        self.assertEqual(entries[1].kind, "Visita")
        self.assertEqual(entries[1].url, "https://www.sqlite.org/wal.html")
        self.assertEqual(entries[1].duration_sec, 95)

    def test_takeout_json_html_and_chrome_history(self) -> None:
        search_json = json.dumps(
            [
                {
                    "title": "Cercato architettura syncthing obsidian",
                    "titleUrl": "https://www.google.com/search?q=architettura+syncthing+obsidian",
                    "time": "2026-12-29T16:10:00.000Z",
                },
                {
                    "title": "Visitato Syncthing Documentation",
                    "titleUrl": "https://www.google.com/url?q=https://docs.syncthing.net/users/ignoring.html",
                    "time": "2026-12-29T16:12:00.000Z",
                },
            ]
        ).encode("utf-8")

        parsed_s = parse_takeout_search_json(search_json)
        self.assertEqual(len(parsed_s), 2)
        self.assertEqual(parsed_s[0].kind, "Ricerca")
        self.assertEqual(parsed_s[0].title_or_query, "architettura syncthing obsidian")
        self.assertEqual(parsed_s[1].url, "https://docs.syncthing.net/users/ignoring.html")

        search_html = (
            '<div class="content-cell">Cercato <a href="https://www.google.com/search?q=hrv+ciclismo">hrv ciclismo</a>'
            "<br>29 dic 2026, 19:05:00 CET</div>"
        ).encode("utf-8")
        parsed_h = parse_takeout_search_html(search_html)
        self.assertEqual(len(parsed_h), 1)
        self.assertEqual(parsed_h[0].title_or_query, "hrv ciclismo")
        self.assertEqual(parsed_h[0].timestamp.strftime("%Y-%m-%d %H:%M"), "2026-12-29 19:05")

        chrome_json = json.dumps(
            {
                "Browser History": [
                    {
                        "title": "Guida Zone Potenza Ciclismo",
                        "url": "https://example.org/guide/ciclismo-potenza?fbclid=abc",
                        "time_usec": 1798567200_000_000,  # 2026-12-29 18:00:00 UTC
                    }
                ]
            }
        ).encode("utf-8")
        parsed_c = parse_takeout_chrome_history_json(chrome_json)
        self.assertEqual(len(parsed_c), 1)
        self.assertEqual(parsed_c[0].source, "Chrome")
        self.assertEqual(parsed_c[0].url, "https://example.org/guide/ciclismo-potenza")

        # Verifica estrazione da ZIP Takeout ignorando cartelle non pertinenti
        zip_path = self.root / "takeout-test.zip"
        with zipfile.ZipFile(zip_path, "w") as zf:
            zf.writestr("Takeout/My Activity/Search/MyActivity.json", search_json)
            zf.writestr("Takeout/Chrome/History.json", chrome_json)
            zf.writestr("Takeout/YouTube and YouTube Music/history/watch-history.json", b"[]")

        zip_entries = extract_entries_from_takeout_zip(zip_path)
        self.assertEqual(len(zip_entries), 3)

    def test_end_to_end_sync_dedup_and_search(self) -> None:
        opera_dir = self.root / "OperaSync"
        opera_dir.mkdir(parents=True)
        db_file = opera_dir / "History"

        conn = sqlite3.connect(db_file)
        cur = conn.cursor()
        cur.execute(
            "CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT, title TEXT, visit_count INTEGER, last_visit_time INTEGER)"
        )
        cur.execute(
            "CREATE TABLE visits (id INTEGER PRIMARY KEY, url INTEGER, visit_time INTEGER, visit_duration INTEGER)"
        )
        dt = datetime(2026, 12, 29, 18, 0, 0, tzinfo=timezone.utc)
        cur.execute(
            "INSERT INTO urls VALUES (1, 'https://docs.python.org/3/library/zoneinfo.html', 'zoneinfo — IANA time zone support', 2, ?)",
            (_to_webkit_us(dt),),
        )
        cur.execute(
            "INSERT INTO visits VALUES (1, 1, ?, 120000000)",
            (_to_webkit_us(dt),),
        )
        conn.commit()
        conn.close()

        # Prima sincronizzazione (senza token.json Drive, salta Takeout senza errori)
        res1 = sync_history(distill=True, dry_run=False)
        self.assertEqual(res1["written_rows"], 1)
        self.assertIn("web_history/2026-12.md", res1["updated_files"])
        self.assertEqual(res1["distilled_queued"], 1)

        # Verifica INDEX.md e web_history/2026-12.md
        index_txt = (self.repo_dir / "INDEX.md").read_text(encoding="utf-8")
        self.assertIn("`web_history/2026-12.md`", index_txt)

        # Seconda sincronizzazione: 0 duplicati
        res2 = sync_history(distill=True, dry_run=False)
        self.assertEqual(res2["written_rows"], 0)

        # Ricerca tramite tool search_web_history
        found = search_web_history("zoneinfo", date_from="2026-12-01", date_to="2026-12-31")
        self.assertIn("zoneinfo — IANA time zone support", found)
        self.assertIn("https://docs.python.org/3/library/zoneinfo.html", found)

        not_found = search_web_history("ricetta tiramisu")
        self.assertIn("Nessun risultato trovato", not_found)


if __name__ == "__main__":
    unittest.main()