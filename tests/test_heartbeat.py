import json
import os
import shutil
import sys
import tarfile
import tempfile
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

# Ambiente isolato se eseguito standalone
if "TELEGRAM_BOT_TOKEN" not in os.environ:
    _HB_ROOT = Path(tempfile.mkdtemp(prefix="sb_hb_env_"))
    (_HB_ROOT / "repo").mkdir(parents=True, exist_ok=True)
    (_HB_ROOT / "config").mkdir(parents=True, exist_ok=True)
    os.environ["TELEGRAM_BOT_TOKEN"] = "123456:TEST_SECRET_TOKEN_HB"
    os.environ["ALLOWED_USER_ID"] = "999999"
    os.environ["GEMINI_API_KEY"] = "AIzaTEST_SECRET_GEMINI_HB"
    os.environ["REPO_DIR"] = str(_HB_ROOT / "repo")
    os.environ["CONFIG_DIR"] = str(_HB_ROOT / "config")
    os.environ["WORKER_CHAT_ID"] = "-1005879650921"
    os.environ["WORKER_THREAD_ID"] = "151"
    os.environ["DRY_RUN"] = "false"

APP_DIR = Path(__file__).resolve().parent.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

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

import local_worker  # noqa: E402
import weekly_backup  # noqa: E402
from brain import heartbeat as hb  # noqa: E402
from brain import hybrid_search, queue_tools, security  # noqa: E402

ROME = ZoneInfo("Europe/Rome")


class TestHeartbeatWindowsAndIdempotency(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sb_hb_test_"))
        self.repo = self.tmp / "repo"
        self.cfg = self.tmp / "config"
        self.repo.mkdir()
        self.cfg.mkdir()
        self.state_file = self.cfg / "heartbeat_state.json"

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_is_in_window_matching(self):
        t_night = datetime(2026, 12, 29, 3, 15, tzinfo=ROME)
        t_brief = datetime(2026, 12, 29, 6, 45, tzinfo=ROME)
        t_old_brief = datetime(2026, 12, 29, 8, 15, tzinfo=ROME)
        t_garmin = datetime(2026, 12, 29, 9, 30, tzinfo=ROME)

        self.assertTrue(hb.is_in_window(t_night, "02:30", "04:30"))
        self.assertFalse(hb.is_in_window(t_brief, "02:30", "04:30"))
        self.assertTrue(hb.is_in_window(t_brief, "06:00", "07:30"))
        self.assertFalse(hb.is_in_window(t_old_brief, "06:00", "07:30"))
        self.assertTrue(hb.is_in_window(t_garmin, "09:00", "10:30"))
        # Wrap mezzanotte
        self.assertTrue(hb.is_in_window(datetime(2026, 12, 29, 23, 45, tzinfo=ROME), "23:00", "01:00"))

    def test_nightly_order_silence_and_idempotency(self):
        sunday_night = datetime(2026, 12, 27, 3, 0, tzinfo=ROME)  # Sunday = 6
        self.assertEqual(sunday_night.weekday(), 6)
        mock_send = MagicMock()

        with (
            patch.object(hb, "run_nightly_garmin_phase", return_value={"ok": True}) as m_garmin,
            patch.object(hb, "run_nightly_tidy_phase", return_value={"ok": True}) as m_tidy,
            patch.object(hb, "run_weekly_backup_phase", return_value={"ok": True}) as m_backup,
        ):
            def _mark_garmin(state, now_dt, dry_run=False):
                state["last_runs"]["nightly_garmin"] = now_dt.strftime("%Y-%m-%d")
                return {"ok": True}

            def _mark_tidy(state=None, now_dt=None, **kw):
                state["last_runs"]["nightly_tidy"] = now_dt.strftime("%Y-%m-%d")
                return {"ok": True}

            def _mark_bkp(state=None, now_dt=None, **kw):
                iy, iw, _ = now_dt.isocalendar()
                state["last_runs"]["weekly_backup"] = f"{iy}-W{iw:02d}"
                return {"ok": True}

            m_garmin.side_effect = _mark_garmin
            m_tidy.side_effect = _mark_tidy
            m_backup.side_effect = _mark_bkp

            res1 = hb.run_heartbeat(
                now_dt=sunday_night,
                state_file=self.state_file,
                repo_dir=self.repo,
                config_dir=self.cfg,
                send_fn=mock_send,
            )
            self.assertEqual(res1["executed"], ["nightly_garmin", "nightly_tidy", "weekly_backup"])
            mock_send.assert_not_called()

            # Secondo battito nella stessa finestra: zero riesecuzioni
            res2 = hb.run_heartbeat(
                now_dt=sunday_night.replace(minute=30),
                state_file=self.state_file,
                repo_dir=self.repo,
                config_dir=self.cfg,
                send_fn=mock_send,
            )
            self.assertEqual(res2["executed"], [])
            mock_send.assert_not_called()

    def test_pause_resume_and_force(self):
        hb.set_heartbeat_paused(True, self.state_file)
        t_brief = datetime(2026, 12, 29, 6, 30, tzinfo=ROME)
        with patch.object(hb, "run_morning_brief_phase", return_value={"ok": True}) as m_brief:
            res_paused = hb.run_heartbeat(
                now_dt=t_brief, state_file=self.state_file, repo_dir=self.repo, config_dir=self.cfg
            )
            self.assertTrue(res_paused["paused"])
            m_brief.assert_not_called()

            # --force bypassa la pausa
            res_forced = hb.run_heartbeat(
                now_dt=t_brief,
                force=True,
                only="morning_brief",
                state_file=self.state_file,
                repo_dir=self.repo,
                config_dir=self.cfg,
            )
            self.assertEqual(res_forced["executed"], ["morning_brief"])
            m_brief.assert_called_once()

        hb.set_heartbeat_paused(False, self.state_file)
        self.assertFalse(hb.load_heartbeat_state(self.state_file)["paused"])

    def test_heartbeat_md_auto_created_and_registered(self):
        (self.repo / "INDEX.md").write_text("# Indice\n", encoding="utf-8")
        hb_path = hb.ensure_heartbeat_file(self.repo)
        self.assertTrue(hb_path.exists())
        self.assertIn("HEARTBEAT.md", (self.repo / "INDEX.md").read_text(encoding="utf-8"))
        cfg = hb.load_heartbeat_config(self.repo)
        self.assertEqual(cfg["windows"]["morning_brief"], ("06:00", "07:30"))


class TestHeartbeatOperationsAndSecurity(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="sb_hb_ops_"))
        self.repo = self.tmp / "repo"
        self.cfg = self.tmp / "config"
        self.repo.mkdir()
        self.cfg.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_log_rotation_copytruncate(self):
        big_log = self.cfg / "bot.log"
        small_log = self.cfg / "worker.log"
        big_log.write_bytes(b"A" * 2048)
        small_log.write_bytes(b"B" * 100)
        rotated = hb.rotate_logs(config_dir=self.cfg, max_bytes=1024)
        self.assertEqual(rotated, ["bot.log"])
        self.assertEqual(big_log.stat().st_size, 0)
        self.assertTrue((self.cfg / "bot.log.1").exists())
        self.assertEqual((self.cfg / "bot.log.1").stat().st_size, 2048)
        self.assertEqual(small_log.stat().st_size, 100)

    def test_nightly_tidy_inbox_empty_vs_nonempty_and_garmin_index(self):
        (self.repo / "inbox.md").write_text(
            "# Inbox\n\nNote rapide e acquisizioni in attesa di categorizzazione.\n",
            encoding="utf-8",
        )
        (self.repo / "garmin_data").mkdir()
        (self.repo / "garmin_data" / "_INDEX.md").write_text("# Garmin\n", encoding="utf-8")
        (self.repo / "uni").mkdir()
        (self.repo / "uni" / "appunti.md").write_text("# Analisi Matematica\nLimiti.\n", encoding="utf-8")

        mock_enq = MagicMock()
        with patch.object(hb, "reindex_all_notes", return_value={"indexed": 2, "embedded": 1, "removed": 0}):
            res_empty = hb.run_nightly_tidy_phase(
                state=hb._default_state(),
                repo_dir=self.repo,
                config_dir=self.cfg,
                enqueue_fn=mock_enq,
            )
        self.assertFalse(res_empty["inbox_enqueued"])
        mock_enq.assert_not_called()
        self.assertTrue((self.repo / "uni" / "_INDEX.md").exists())
        self.assertIn("garmin_data/", (self.repo / "INDEX.md").read_text(encoding="utf-8"))

        # Aggiunge nota in inbox.md -> deve accodare task silenzioso al Cuoco
        (self.repo / "inbox.md").write_text(
            "# Inbox\n\nComprare copertoncino bici 28mm.\n",
            encoding="utf-8",
        )
        with patch.object(hb, "reindex_all_notes", return_value={"indexed": 2, "embedded": 1, "removed": 0}):
            res_full = hb.run_nightly_tidy_phase(
                state=hb._default_state(),
                repo_dir=self.repo,
                config_dir=self.cfg,
                enqueue_fn=mock_enq,
            )
        self.assertTrue(res_full["inbox_enqueued"])
        mock_enq.assert_called_once()
        self.assertFalse(mock_enq.call_args.kwargs["notify_on_complete"])

    def test_daytime_prefilter_zero_llm_when_unchanged_and_taint_on_external(self):
        state = hb._default_state()
        now_dt = datetime(2026, 12, 29, 12, 0, tzinfo=ROME)
        mock_enq = MagicMock()
        with (
            patch.object(hb, "_invoke_garmin_signals_hook", return_value={"ok": False, "configured": False, "alerts": []}),
            patch.object(hb, "send_message") as mock_send,
        ):
            res_idle = hb.run_daytime_check_phase(
                state=state,
                now_dt=now_dt,
                repo_dir=self.repo,
                list_events_fn=lambda **kw: "Nessun evento",
                get_gmail_accounts_fn=lambda: {"PRINCIPALE": Path("t.json")},
                search_emails_fn=lambda **kw: "Nessuna email trovata.",
                enqueue_fn=mock_enq,
                send_fn=mock_send,
            )
            self.assertEqual(res_idle["changes"], [])
            self.assertFalse(res_idle["task_enqueued"])
            mock_enq.assert_not_called()
            mock_send.assert_not_called()

            # Arriva nuova email esterna -> wrap <DATI_ESTERNI_NON_FIDATI> + tainted_source=True
            res_mail = hb.run_daytime_check_phase(
                state=state,
                now_dt=now_dt,
                repo_dir=self.repo,
                list_events_fn=lambda **kw: "Nessun evento",
                get_gmail_accounts_fn=lambda: {"PRINCIPALE": Path("t.json")},
                search_emails_fn=lambda **kw: "<DATI_ESTERNI_NON_FIDATI>\n- [Account: PRINCIPALE] ID: msg999 | Oggetto: Scadenza\n</DATI_ESTERNI_NON_FIDATI>",
                enqueue_fn=mock_enq,
                send_fn=mock_send,
            )
            self.assertTrue(res_mail["task_enqueued"])
            kwargs = mock_enq.call_args.kwargs
            self.assertTrue(kwargs["tainted_source"])
            self.assertFalse(kwargs["notify_on_complete"])
            self.assertIn("<DATI_ESTERNI_NON_FIDATI>", kwargs["instructions"])
            self.assertIn("</DATI_ESTERNI_NON_FIDATI>", kwargs["instructions"])

    def test_morning_brief_single_slot_guard_and_fallback(self):
        fake_ctx = {
            "now_str": "2026-12-29 06:30",
            "calendar": "- 09:00 Riunione",
            "emails": "<DATI_ESTERNI_NON_FIDATI>\nMail ok\n</DATI_ESTERNI_NON_FIDATI>",
            "inbox": "vuota",
            "index": "# Index",
            "queue": "vuota",
            "health": "Batteria 90%",
            "fitness": "CTL 60.0 | TSB -5.0",
        }
        mock_send = MagicMock()
        mock_llm = MagicMock()
        res_busy = hb.run_morning_brief_phase(
            state=hb._default_state(),
            context_fn=lambda: fake_ctx,
            busy_worker_fn=lambda: {"id": "t1", "title": "Occupato"},
            llama_ready_fn=lambda: True,
            local_llm_fn=mock_llm,
            send_fn=mock_send,
        )
        self.assertFalse(res_busy["used_llm"])
        mock_llm.assert_not_called()
        self.assertIn("CTL 60.0", res_busy["text"])
        mock_send.assert_called_once()

    def test_worker_silent_task_and_taint_propagation(self):
        # Task silenzioso che risponde SILENZIO -> nessuna notifica Telegram
        silent_task = {
            "id": "sil01",
            "title": "Tidy inbox",
            "instructions": "Riordina",
            "notify_on_complete": False,
            "tainted_source": True,
        }
        mock_send = MagicMock()
        with (
            patch.object(local_worker, "run_single_task", return_value=(True, "SILENZIO")),
            patch.object(local_worker, "complete_task", return_value=0),
        ):
            ok, notified, _ = local_worker.execute_and_notify_task(silent_task, send_fn=mock_send)
            self.assertTrue(ok)
            self.assertFalse(notified)
            mock_send.assert_not_called()

        # Se la risposta non è SILENZIO -> invia notifica silenziosa
        with (
            patch.object(local_worker, "run_single_task", return_value=(True, "Scadenza domani mattina!")),
            patch.object(local_worker, "complete_task", return_value=0),
        ):
            ok2, notified2, _ = local_worker.execute_and_notify_task(silent_task, send_fn=mock_send)
            self.assertTrue(ok2)
            self.assertTrue(notified2)
            self.assertTrue(mock_send.call_args.kwargs["disable_notification"])

    def test_weekly_backup_excludes_garmin_data(self):
        bkp_dir = self.tmp / "backups"
        (self.repo / "note.md").write_text("# Nota\n", encoding="utf-8")
        (self.repo / "garmin_data" / "activities").mkdir(parents=True)
        (self.repo / "garmin_data" / "activities" / "2026-12.md").write_text("# Garmin\n", encoding="utf-8")
        res = weekly_backup.create_local_backup(
            repo_dir=self.repo, backups_dir=bkp_dir, git_max_mb=50.0, max_local=2
        )
        with tarfile.open(res["archive_path"], "r:gz") as tar:
            names = tar.getnames()
        self.assertTrue(any(n.endswith("note.md") for n in names))
        self.assertFalse(any("garmin_data" in n for n in names))

    def test_hybrid_search_excludes_garmin_embeddings_and_granular_cards(self):
        self.assertTrue(hybrid_search._is_garmin_data("garmin_data/wellness/2026-12.md"))
        self.assertTrue(hybrid_search._is_garmin_granular_activity("garmin_data/activities/2026/2026-12-29_12345.md"))
        self.assertFalse(hybrid_search._is_garmin_granular_activity("garmin_data/activities/2026-12.md"))

        orig_repo = hybrid_search.REPO_DIR
        orig_db = hybrid_search.SEARCH_DB_PATH
        try:
            hybrid_search.REPO_DIR = self.repo
            hybrid_search.SEARCH_DB_PATH = self.cfg / "search_test.db"
            (self.repo / "normale.md").write_text("# Allenamento Obiettivi\nMaratona 2027.\n", encoding="utf-8")
            (self.repo / "garmin_data" / "activities" / "2026").mkdir(parents=True)
            (self.repo / "garmin_data" / "activities" / "2026-12.md").write_text("# Garmin Attivita 2026-12\nBusto Arsizio\n", encoding="utf-8")
            (self.repo / "garmin_data" / "activities" / "2026" / "2026-12-29_999.md").write_text("# Scheda FIT\n", encoding="utf-8")

            with patch.object(hybrid_search, "_fetch_embedding", return_value=[0.1, 0.2]) as mock_emb:
                stats = hybrid_search.reindex_all_notes(compute_embeddings=True)
                self.assertEqual(stats["total"], 2)  # normale.md + 2026-12.md (scheda granulare esclusa!)
                self.assertEqual(stats["embedded"], 1)  # solo normale.md (garmin_data esclusa da embedding!)
                self.assertEqual(mock_emb.call_count, 1)
        finally:
            hybrid_search.REPO_DIR = orig_repo
            hybrid_search.SEARCH_DB_PATH = orig_db

    def test_heartbeat_state_atomic_and_protected_files(self):
        security.atomic_write_text(self.cfg / "atomic.json", json.dumps({"ok": True}))
        self.assertEqual(json.loads((self.cfg / "atomic.json").read_text(encoding="utf-8")), {"ok": True})
        self.assertIn("HEARTBEAT.md", security.PROTECTED_FILES)


if __name__ == "__main__":
    unittest.main()
