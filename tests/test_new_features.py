import json
import os
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

# Configura ambiente fittizio isolato PRIMA di importare brain.*
_TEST_ROOT = Path(tempfile.mkdtemp(prefix="sb_unit_tests_"))
_TEST_REPO = _TEST_ROOT / "repo"
_TEST_CONFIG = _TEST_ROOT / "config"
_TEST_REPO.mkdir(parents=True, exist_ok=True)
_TEST_CONFIG.mkdir(parents=True, exist_ok=True)

os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TEST_SECRET_TOKEN_ABC"
os.environ["ALLOWED_USER_ID"] = "999999"
os.environ["GEMINI_API_KEY"] = "AIzaTEST_SECRET_GEMINI_KEY_XYZ"
os.environ["REPO_DIR"] = str(_TEST_REPO)
os.environ["CONFIG_DIR"] = str(_TEST_CONFIG)
os.environ["WORKER_CHAT_ID"] = "999999"
os.environ["WORKER_THREAD_ID"] = "1"
os.environ["DRY_RUN"] = "false"

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

# Stub leggeri per librerie Termux opzionali eventualmente assenti in ambienti test Windows
for _mod_name, _attrs in (
    ("fpdf", {"FPDF": object}),
    ("bs4", {"BeautifulSoup": object}),
    ("ddgs", {"DDGS": object}),
):
    if _mod_name not in sys.modules:
        try:
            __import__(_mod_name)
        except ImportError:
            _stub = types.ModuleType(_mod_name)
            for _k, _v in _attrs.items():
                setattr(_stub, _k, _v)
            sys.modules[_mod_name] = _stub

import bot  # noqa: E402
import local_worker  # noqa: E402
import morning_brief  # noqa: E402
import weekly_backup  # noqa: E402
from brain import code_tools, hybrid_search, local_llm, local_media, queue_tools, system_monitor  # noqa: E402
from brain.gemini_client import GeminiHTTPError  # noqa: E402


def tearDownModule():
    shutil.rmtree(_TEST_ROOT, ignore_errors=True)


class TestSystemMonitor(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sb_mon_"))
        self.orig_alert_file = system_monitor.ALERT_STATE_FILE
        self.orig_alert_lock = system_monitor.ALERT_STATE_LOCK
        system_monitor.ALERT_STATE_FILE = self.tmp / "alert_state.json"
        system_monitor.ALERT_STATE_LOCK = self.tmp / "alert_state.lock"

    def tearDown(self):
        system_monitor.ALERT_STATE_FILE = self.orig_alert_file
        system_monitor.ALERT_STATE_LOCK = self.orig_alert_lock
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_battery_parsing_and_missing(self):
        bat_dir = self.tmp / "battery"
        bat_dir.mkdir()
        (bat_dir / "capacity").write_text("27\n", encoding="utf-8")
        (bat_dir / "status").write_text("Discharging\n", encoding="utf-8")
        (bat_dir / "temp").write_text("435\n", encoding="utf-8")

        info = system_monitor.read_battery_status(bat_dir)
        self.assertTrue(info["available"])
        self.assertEqual(info["capacity_pct"], 27)
        self.assertEqual(info["status"], "Discharging")
        self.assertAlmostEqual(info["temp_c"], 43.5)

        with patch.object(system_monitor, "_read_battery_via_termux_api", return_value=None):
            missing = system_monitor.read_battery_status(self.tmp / "nonexistent")
        self.assertFalse(missing["available"])
        self.assertIsNone(missing["temp_c"])

    def test_ram_parsing(self):
        meminfo = self.tmp / "meminfo"
        meminfo.write_text(
            "MemTotal:       12288000 kB\n"
            "MemFree:         2000000 kB\n"
            "MemAvailable:    6144000 kB\n",
            encoding="utf-8",
        )
        ram = system_monitor.read_ram_status(meminfo)
        self.assertTrue(ram["available"])
        self.assertAlmostEqual(ram["total_mb"], 12000.0)
        self.assertAlmostEqual(ram["avail_mb"], 6000.0)
        self.assertAlmostEqual(ram["used_pct"], 50.0)

    def test_alert_cooldown_persistence(self):
        bat = {"available": True, "capacity_pct": 25, "status": "Discharging", "temp_c": 44.0}
        first = system_monitor.evaluate_health_alerts(battery_info=bat, now_ts=1000.0, cooldown_seconds=3600)
        self.assertEqual({k for k, _ in first}, {"battery_temp", "battery_low"})

        # Entro 60 min: nessuna ri-notifica
        second = system_monitor.evaluate_health_alerts(battery_info=bat, now_ts=2000.0, cooldown_seconds=3600)
        self.assertEqual(second, [])

        # Dopo 60 min: solo la soglia ancora superata (battery_temp)
        bat_charged = {"available": True, "capacity_pct": 80, "status": "Charging", "temp_c": 43.2}
        third = system_monitor.evaluate_health_alerts(battery_info=bat_charged, now_ts=4700.0, cooldown_seconds=3600)
        self.assertEqual([k for k, _ in third], ["battery_temp"])

    def test_llama_health_and_log_tail(self):
        mock_resp = MagicMock(status_code=200)
        with patch.object(system_monitor.requests, "get", return_value=mock_resp):
            health = system_monitor.check_llama_health("http://127.0.0.1:8080/health")
            self.assertTrue(health["ok"])
            self.assertEqual(health["status"], "online")

        log_f = self.tmp / "sample.log"
        log_f.write_text("line1\nline2\nline3\nline4\n", encoding="utf-8")
        tail = system_monitor.read_log_tail(log_f, max_lines=2)
        self.assertEqual(tail, "line3\nline4")


class TestCodeSandbox(unittest.TestCase):
    def test_run_valid_script_and_no_secrets_in_env(self):
        code = (
            "import os\n"
            "print('RESULT=', 2 + 2)\n"
            "print('KEYS=', ','.join(sorted(os.environ.keys())))\n"
            "print('HAS_GEMINI=', 'GEMINI_API_KEY' in os.environ)\n"
            "print('HAS_TG=', any(k.startswith('TELEGRAM_') for k in os.environ))\n"
        )
        out = code_tools.run_python_sandbox(code, "calc_test.py")
        self.assertIn("Exit code: 0", out)
        self.assertIn("RESULT= 4", out)
        self.assertIn("HAS_GEMINI= False", out)
        self.assertIn("HAS_TG= False", out)
        self.assertNotIn("AIzaTEST_SECRET_GEMINI_KEY_XYZ", out)
        self.assertNotIn("TEST_SECRET_TOKEN_ABC", out)

        safe_env = code_tools._build_safe_env()
        self.assertEqual(set(safe_env.keys()), {"PATH", "LANG"})

    def test_block_path_traversal(self):
        for bad_name in ("../escape.py", "sub/script.py", "a\\b.py", "run.sh", ".hidden.py"):
            with self.assertRaises(ValueError, msg=f"Avrebbe dovuto bloccare: {bad_name}"):
                code_tools.run_python_sandbox("print(1)", bad_name)

    def test_block_forbidden_code_patterns(self):
        samples = [
            "p = 'second-brain-config'",
            "open('.env')",
            "x = 'my_token_var'",
            "y = 'credentials.json'",
            "import subprocess",
            "import socket",
        ]
        for snippet in samples:
            with self.assertRaises(ValueError, msg=f"Avrebbe dovuto bloccare: {snippet}"):
                code_tools.run_python_sandbox(snippet, "bad.py")

    def test_truncation_and_timeout(self):
        code_long = "print('A' * 6000)"
        out = code_tools.run_python_sandbox(code_long, "long_out.py")
        self.assertIn("troncato a 4000 caratteri", out)

        import subprocess as real_sp
        with patch.object(
            code_tools.subprocess,
            "run",
            side_effect=real_sp.TimeoutExpired(cmd="python", timeout=15, output="parziale"),
        ):
            res = code_tools.run_python_sandbox("while True: pass", "slow.py")
            self.assertIn("timeout (15s)", res)
            self.assertIn("parziale", res)

    def test_posix_rlimit_helper(self):
        calls = []
        fake_resource = types.SimpleNamespace(
            RLIMIT_CPU=1,
            RLIMIT_FSIZE=2,
            setrlimit=lambda kind, limits: calls.append((kind, limits)),
        )
        with patch.dict(sys.modules, {"resource": fake_resource}):
            fn = code_tools._make_posix_preexec(15, 10 * 1024 * 1024)
            fn()
        self.assertEqual(
            calls,
            [(1, (15, 15)), (2, (10 * 1024 * 1024, 10 * 1024 * 1024))],
        )


class TestHybridSearch(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sb_idx_"))
        self.orig_repo = hybrid_search.REPO_DIR
        self.orig_db = hybrid_search.SEARCH_DB_PATH
        self.repo = self.tmp / "vault"
        self.repo.mkdir()
        hybrid_search.REPO_DIR = self.repo
        hybrid_search.SEARCH_DB_PATH = self.tmp / "search_index.db"

    def tearDown(self):
        hybrid_search.REPO_DIR = self.orig_repo
        hybrid_search.SEARCH_DB_PATH = self.orig_db
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_wal_pragma_and_bm25_search(self):
        (self.repo / "progetti").mkdir()
        (self.repo / "progetti" / "meteo.md").write_text(
            "# App Meteo\nPrevisioni pioggia e temperatura a Milano.\n",
            encoding="utf-8",
        )
        (self.repo / "uni.md").write_text(
            "# Esame Fisica\nAppunti di termodinamica e calore.\n",
            encoding="utf-8",
        )

        stats = hybrid_search.reindex_all_notes(compute_embeddings=False)
        self.assertEqual(stats["indexed"], 2)

        conn = hybrid_search._connect()
        try:
            mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            busy = conn.execute("PRAGMA busy_timeout;").fetchone()[0]
            self.assertEqual(str(mode).lower(), "wal")
            self.assertEqual(int(busy), 10000)
        finally:
            conn.close()

        results, mode_used = hybrid_search.search_hybrid("Milano pioggia", use_embeddings=False)
        self.assertEqual(mode_used, "BM25")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["rel_path"], "progetti/meteo.md")

        # Caratteri speciali FTS5 non devono generare errori
        special_res, _ = hybrid_search.search_hybrid('Milano: "test"-ok?', use_embeddings=False)
        self.assertTrue(isinstance(special_res, list))

        # Rimozione nota
        (self.repo / "uni.md").unlink()
        hybrid_search.remove_note_from_index("uni.md")
        after, _ = hybrid_search.search_hybrid("termodinamica", use_embeddings=False)
        self.assertEqual(after, [])

    def test_cosine_similarity_pure_python(self):
        self.assertAlmostEqual(hybrid_search.cosine_similarity([1.0, 0.0], [1.0, 0.0]), 1.0)
        self.assertAlmostEqual(hybrid_search.cosine_similarity([1.0, 0.0], [0.0, 1.0]), 0.0)
        self.assertAlmostEqual(hybrid_search.cosine_similarity([1.0, 0.0], [-1.0, 0.0]), -1.0)
        self.assertEqual(hybrid_search.cosine_similarity([], []), 0.0)
        self.assertEqual(hybrid_search.cosine_similarity([1.0], [1.0, 2.0]), 0.0)
        self.assertEqual(hybrid_search.cosine_similarity([0.0, 0.0], [1.0, 0.0]), 0.0)

    def test_hybrid_fusion_and_offline_fallback(self):
        (self.repo / "a.md").write_text("# Frutta\nMele verdi e pere.\n", encoding="utf-8")
        (self.repo / "b.md").write_text("# Auto\nMotore elettrico e ricarica batteria.\n", encoding="utf-8")

        def fake_embed(text, timeout=6.0):
            if "Auto" in text or "veicolo" in text:
                return [0.0, 1.0]
            return [1.0, 0.0]

        with patch.object(hybrid_search, "_fetch_embedding", side_effect=fake_embed):
            stats = hybrid_search.reindex_all_notes(compute_embeddings=True)
            self.assertEqual(stats["embedded"], 2)

            res, mode = hybrid_search.search_hybrid("veicolo", use_embeddings=True)
            self.assertEqual(mode, "ibrida")
            self.assertGreaterEqual(len(res), 1)
            self.assertEqual(res[0]["rel_path"], "b.md")

        # Fallback trasparente BM25 se embedding offline
        with patch.object(hybrid_search, "_fetch_embedding", return_value=None):
            res_off, mode_off = hybrid_search.search_hybrid("Mele", use_embeddings=True)
            self.assertEqual(mode_off, "BM25")
            self.assertEqual(res_off[0]["rel_path"], "a.md")


class TestLocalFallbackAndModes(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sb_mode_"))
        self.orig_ai_mode = local_llm.AI_MODE_FILE
        local_llm.AI_MODE_FILE = self.tmp / "ai_mode.json"

    def tearDown(self):
        local_llm.AI_MODE_FILE = self.orig_ai_mode
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_ai_mode_persistence(self):
        self.assertEqual(local_llm.get_ai_mode(), "auto")
        self.assertEqual(local_llm.set_ai_mode("on"), "on")
        self.assertEqual(local_llm.get_ai_mode(), "on")
        self.assertEqual(local_llm.set_ai_mode("off"), "off")
        self.assertEqual(local_llm.get_ai_mode(), "off")
        with self.assertRaises(ValueError):
            local_llm.set_ai_mode("invalid")

    def test_single_slot_guard_blocks_llama_http(self):
        busy = {"id": "abc123", "title": "Analisi lunga", "status": "running"}
        with (
            patch.object(bot, "get_busy_worker_task", return_value=busy),
            patch.object(bot, "call_local_chat_completions") as mock_call,
        ):
            reply = bot.run_local_agent_turn("ciao", None, 999999, None)
            self.assertIn("abc123", reply)
            self.assertIn("occupato", reply.lower())
            mock_call.assert_not_called()

    def test_auto_fallback_on_429_and_503_and_off_mode(self):
        local_llm.set_ai_mode("auto")
        fake_local_resp = {"choices": [{"message": {"content": "Risposta locale ok"}}]}
        for code in (429, 503):
            with (
                patch.object(bot, "send_typing"),
                patch.object(bot, "call_gemini_with_retry", side_effect=GeminiHTTPError(code, "fail")),
                patch.object(bot, "get_busy_worker_task", return_value=None),
                patch.object(bot, "is_llama_ready", return_value=True),
                patch.object(bot, "call_local_chat_completions", return_value=fake_local_resp),
            ):
                reply = bot.run_agent_turn("test", [], 999999, None)
                self.assertIn("Risposta locale ok", reply)
                self.assertIn(f"HTTP {code}", reply)

        # Modalità on: salta Gemini direttamente
        local_llm.set_ai_mode("on")
        with (
            patch.object(bot, "send_typing"),
            patch.object(bot, "call_gemini_with_retry") as mock_gem,
            patch.object(bot, "get_busy_worker_task", return_value=None),
            patch.object(bot, "is_llama_ready", return_value=True),
            patch.object(bot, "call_local_chat_completions", return_value=fake_local_resp),
        ):
            reply_on = bot.run_agent_turn("ciao locale", [], 999999, None)
            mock_gem.assert_not_called()
            self.assertIn("Risposta locale ok", reply_on)

        # Modalità off: non chiama motore locale
        local_llm.set_ai_mode("off")
        with (
            patch.object(bot, "send_typing"),
            patch.object(bot, "call_gemini_with_retry", side_effect=GeminiHTTPError(429, "limit")),
            patch.object(bot, "call_local_chat_completions") as mock_loc,
        ):
            reply_off = bot.run_agent_turn("ciao cloud", [], 999999, None)
            mock_loc.assert_not_called()
            self.assertIn("429", reply_off)


class TestWorkerCodeGroupAndMediaAndBackup(unittest.TestCase):
    def test_worker_select_tools_code_group(self):
        explicit = local_worker.select_tools_for_task({"title": "X", "instructions": "Y", "tool_groups": "code"})
        names_explicit = {t["function"]["name"] for t in explicit}
        self.assertIn("run_python_sandbox", names_explicit)

        inferred = local_worker.select_tools_for_task({"title": "Analisi CSV", "instructions": "Usa Python per mediare"})
        names_inferred = {t["function"]["name"] for t in inferred}
        self.assertIn("run_python_sandbox", names_inferred)

        plain = local_worker.select_tools_for_task({"title": "Riordina note", "instructions": "Aggiorna INDEX.md"})
        names_plain = {t["function"]["name"] for t in plain}
        self.assertNotIn("run_python_sandbox", names_plain)

    def test_local_media_helpers(self):
        content = local_media.build_multimodal_user_content("descrivi", [(b"img", "image/jpeg")])
        self.assertEqual(content[0]["type"], "text")
        self.assertEqual(content[1]["type"], "image_url")
        self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))

        with patch.object(local_media, "is_whisper_available", return_value=False):
            self.assertIsNone(local_media.transcribe_audio_local(b"abc", ".ogg"))

    def test_weekly_backup_exclusions_retention_and_403(self):
        tmp = Path(tempfile.mkdtemp(prefix="sb_bkp_"))
        try:
            repo = tmp / "SecondBrain"
            backups = tmp / "backups"
            (repo / ".git").mkdir(parents=True)
            (repo / ".git" / "big.pack").write_bytes(b"0" * 2048)
            (repo / "nota.md").write_text("# Nota\n", encoding="utf-8")
            (repo / ".syncthing.nota.md.tmp").write_text("temp", encoding="utf-8")
            (repo / "bozza.tmp").write_text("temp2", encoding="utf-8")

            # Forziamo soglia .git bassissima per verificare esclusione
            res = weekly_backup.create_local_backup(
                repo_dir=repo,
                backups_dir=backups,
                git_max_mb=0.0001,
                max_local=2,
            )
            self.assertTrue(res["excluded_git"])
            with tarfile.open(res["archive_path"], "r:gz") as tar:
                names = tar.getnames()
            self.assertTrue(any(n.endswith("nota.md") for n in names))
            self.assertFalse(any(".git" in n for n in names))
            self.assertFalse(any(".syncthing." in n for n in names))
            self.assertFalse(any(n.endswith(".tmp") for n in names))

            # Verifica retention massimo 2 backup
            old1 = backups / "second_brain_backup_20250101_000001.tar.gz"
            old2 = backups / "second_brain_backup_20250101_000002.tar.gz"
            old1.write_bytes(b"1")
            old2.write_bytes(b"2")
            os.utime(old1, (100, 100))
            os.utime(old2, (200, 200))
            res2 = weekly_backup.create_local_backup(
                repo_dir=repo,
                backups_dir=backups,
                git_max_mb=50.0,
                max_local=2,
            )
            remaining = list(backups.glob("second_brain_backup_*.tar.gz"))
            self.assertEqual(len(remaining), 2)
            self.assertTrue(res2["removed_old"])

            # Verifica cattura esplicita HTTP 403 insufficientPermissions
            from googleapiclient.errors import HttpError

            fake_resp = types.SimpleNamespace(status=403, reason="Forbidden")
            http_err = HttpError(fake_resp, b'{"error":{"errors":[{"reason":"insufficientPermissions"}]}}')
            with (
                patch.object(weekly_backup, "_load_drive_creds_unrestricted", return_value=MagicMock()),
                patch.object(weekly_backup, "build", side_effect=http_err),
            ):
                up = weekly_backup.upload_backup_to_drive(res2["archive_path"])
                self.assertFalse(up["uploaded"])
                self.assertEqual(up["error_type"], "insufficient_scope")
                self.assertIn("drive.file", up["message"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_morning_brief_fallback_and_untrusted_wrap(self):
        with (
            patch.object(morning_brief, "list_events", return_value="- 09:00 Standup"),
            patch.object(morning_brief, "_get_gmail_accounts", return_value={"PRINCIPALE": Path("a"), "UNI": Path("b"), "PMST": Path("c")}),
            patch.object(morning_brief, "search_emails", return_value="<DATI_ESTERNI_NON_FIDATI>\nMail test\n</DATI_ESTERNI_NON_FIDATI>"),
            patch.object(morning_brief, "check_local_queue", return_value="Coda vuota"),
        ):
            ctx = morning_brief.collect_morning_context()
            self.assertIn("<DATI_ESTERNI_NON_FIDATI>", ctx["emails"])
            self.assertIn("Account PRINCIPALE", ctx["emails"])
            self.assertIn("Account UNI", ctx["emails"])
            self.assertIn("Account PMST", ctx["emails"])
            fb = morning_brief.build_fallback_brief(ctx)
            self.assertIn("09:00 Standup", fb)


if __name__ == "__main__":
    unittest.main()
