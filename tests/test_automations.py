"""Tests for autonomous second-brain pipelines (daily notes, reminders, auto-tagger, weekly review, health score)."""
from __future__ import annotations

import os
import sys
import tempfile
import types
from datetime import datetime, timedelta
from pathlib import Path

_TEST_ROOT = Path(tempfile.mkdtemp(prefix="sb_auto_tests_"))
_TEST_REPO = _TEST_ROOT / "repo"
_TEST_CONFIG = _TEST_ROOT / "config"
_TEST_REPO.mkdir(parents=True, exist_ok=True)
_TEST_CONFIG.mkdir(parents=True, exist_ok=True)

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:TEST_TOKEN_AUTO")
os.environ.setdefault("ALLOWED_USER_ID", "999999")
os.environ.setdefault("GEMINI_API_KEY", "AIzaTEST_AUTO_KEY")
os.environ.setdefault("REPO_DIR", str(_TEST_REPO))
os.environ.setdefault("CONFIG_DIR", str(_TEST_CONFIG))
os.environ.setdefault("WORKER_CHAT_ID", "999999")
os.environ.setdefault("WORKER_THREAD_ID", "1")
os.environ.setdefault("DRY_RUN", "false")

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

import auditor  # noqa: E402
import auto_tagger  # noqa: E402
import daily_notes  # noqa: E402
import reminders  # noqa: E402
import weekly_review  # noqa: E402
from brain import heartbeat as hb  # noqa: E402


def test_daily_note_creation_rollover_and_append(tmp_path):
    vault = tmp_path / "vault"
    yesterday = datetime(2027, 1, 1, 8, 0)
    today = datetime(2027, 1, 2, 8, 0)

    r_prev = daily_notes.ensure_daily_note(vault, date_dt=yesterday, calendar_text="09:00 Standup")
    assert r_prev["created"] is True
    r_prev["path"].write_text(
        r_prev["path"].read_text(encoding="utf-8") + "\n- [ ] Ship feature X\n- [x] Already done\n",
        encoding="utf-8",
    )

    r_today = daily_notes.ensure_daily_note(vault, date_dt=today, calendar_text="11:00 Design review")
    assert r_today["created"] is True
    assert r_today["rolled_over"] == ["Ship feature X"]
    content = r_today["path"].read_text(encoding="utf-8")
    assert "[[2027-01-01]]" in content
    assert "- [ ] Ship feature X" in content
    assert "Already done" not in content
    assert "11:00 Design review" in content

    # Idempotent on second call
    r_again = daily_notes.ensure_daily_note(vault, date_dt=today)
    assert r_again["created"] is False

    appended = daily_notes.append_to_daily_note(vault, "Quick thought", date_dt=today)
    assert "- [08:00] Quick thought" in appended.read_text(encoding="utf-8")


def test_reminders_scan_format_and_mark_done(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    now = datetime(2027, 1, 2, 10, 0)
    tasks_file = vault / "tasks.md"
    tasks_file.write_text(
        "# Tasks\n"
        "- [ ] Pay invoice due: 2026-12-30\n"
        "- [ ] Call Mario @due(2027-01-02)\n"
        "- [ ] Submit report 2027-01-03\n"
        "- [ ] Read book\n",
        encoding="utf-8",
    )

    buckets = reminders.scan_open_tasks(vault, now_dt=now, upcoming_days=2)
    assert len(buckets["overdue"]) == 1
    assert len(buckets["due_today"]) == 1
    assert len(buckets["upcoming"]) == 1
    assert len(buckets["undated"]) == 1

    msg = reminders.format_reminders_message(buckets)
    assert "TASK SCADUTI (1)" in msg
    assert "TASK IN SCADENZA OGGI (1)" in msg
    assert "PROSSIMI 2 GIORNI (1)" in msg

    done = reminders.mark_task_done(vault, "Call Mario")
    assert done["ok"] is True
    assert "- [x] Call Mario @due(2027-01-02)" in tasks_file.read_text(encoding="utf-8")


def test_auto_tagger_preserves_existing_frontmatter(tmp_path):
    vault = tmp_path / "vault"
    proj_dir = vault / "Projects"
    proj_dir.mkdir(parents=True)

    plain_note = proj_dir / "solar.md"
    plain_note.write_text("# Solar\nSolar inverter monitoring #energy pipeline.\n", encoding="utf-8")
    res1 = auto_tagger.normalize_note_frontmatter(plain_note, vault, write=True)
    assert res1["changed"] is True
    txt1 = plain_note.read_text(encoding="utf-8")
    assert "date:" in txt1
    assert "topic: projects" in txt1
    assert "energy" in txt1

    # Existing custom fields are untouched
    custom = proj_dir / "custom.md"
    custom.write_text("---\ndate: \"2025-05-05\"\ntags: [keep-me]\n---\n\n# Custom\nBody text.\n", encoding="utf-8")
    res2 = auto_tagger.normalize_note_frontmatter(custom, vault, write=True)
    assert res2["changed"] is True
    assert res2["added_fields"] == ["topic"]
    txt2 = custom.read_text(encoding="utf-8")
    assert 'date: "2025-05-05"' in txt2
    assert "tags: [keep-me]" in txt2
    assert "topic: projects" in txt2

    # Second pass is a no-op
    res3 = auto_tagger.normalize_vault_frontmatter(vault, write=True)
    assert res3["updated"] == 0


def test_weekly_review_and_health_score(tmp_path):
    vault = tmp_path / "vault"
    (vault / "People").mkdir(parents=True)
    (vault / "Projects").mkdir(parents=True)
    now = datetime(2027, 1, 3, 20, 0)

    (vault / "People" / "Elena.md").write_text(
        "# Elena\n- [x] Send contract\n- [ ] Schedule follow-up\n",
        encoding="utf-8",
    )
    (vault / "Projects" / "Atlas.md").write_text(
        "# Atlas\nLinked to [[Elena]].\n",
        encoding="utf-8",
    )

    rev = weekly_review.generate_weekly_review(
        vault,
        now_dt=now,
        llm_fn=lambda _: "Settimana produttiva sul progetto Atlas.",
    )
    assert rev["path"].exists()
    assert len(rev["done_tasks"]) == 1
    assert len(rev["open_tasks"]) == 1
    assert len(rev["updated_dossiers"]) == 2
    assert 0 <= rev["health_score"] <= 100
    assert "Settimana produttiva sul progetto Atlas." in rev["path"].read_text(encoding="utf-8")

    # Health score penalizes orphans and stale tasks
    old_ts = (now - timedelta(days=30)).timestamp()
    stale_note = vault / "old_orphan.md"
    stale_note.write_text("# Old\n- [ ] Forgotten task\n", encoding="utf-8")
    os.utime(stale_note, (old_ts, old_ts))
    aud = auditor.run_vault_audit(vault, stale_days=14, now_dt=now)
    assert aud["health_score"] < 100
    assert "Vault Health Score" in aud["digest_path"].read_text(encoding="utf-8")


def test_nightly_tidy_runs_autonomous_maintenance_silently(tmp_path):
    vault = tmp_path / "vault"
    cfg = tmp_path / "cfg"
    vault.mkdir()
    cfg.mkdir()
    (vault / "note.md").write_text("# Plain Note\nProgetto Phoenix kickoff with updates.\n", encoding="utf-8")

    enqueued = []
    res = hb.run_nightly_tidy_phase(
        state=None,
        now_dt=datetime(2027, 1, 2, 3, 0),
        dry_run=False,
        compute_embeddings=False,
        repo_dir=vault,
        config_dir=cfg,
        enqueue_fn=lambda **kw: enqueued.append(kw),
    )
    assert res["ok"] is True
    assert enqueued == []  # inbox empty -> zero LLM tasks
    assert (vault / "Audit-Digest.md").exists()
    assert "topic:" in (vault / "note.md").read_text(encoding="utf-8")


def test_voice_mime_normalization_and_fallback():
    from unittest.mock import patch
    import bot
    from brain import gemini_client, local_media

    # Strip '; codecs=opus' that Gemini inlineData rejects
    assert gemini_client.normalize_mime_type("audio/ogg; codecs=opus") == "audio/ogg"
    part = gemini_client.part_bytes(b"abc", "audio/ogg; codecs=opus")
    assert part["inlineData"]["mimeType"] == "audio/ogg"

    # whisper timeout returns None instead of crashing bot loop
    import subprocess as sp
    with (
        patch.object(local_media, "is_whisper_available", return_value=True),
        patch.object(local_media.subprocess, "run", side_effect=sp.TimeoutExpired(cmd="whisper", timeout=180)),
    ):
        assert local_media.transcribe_audio_local(b"oggdata", ".wav") is None

    # Fallback chain: whisper unavailable -> Gemini cloud transcription -> reply with header
    with (
        patch.object(bot, "transcribe_audio_local", return_value=None),
        patch.object(bot, "get_ai_mode", return_value="auto"),
        patch.object(bot, "transcribe_audio_gemini", return_value="Che impegni ho domani?"),
        patch.object(bot, "run_agent_turn", return_value="Domani hai Standup alle 09:00.") as mock_turn,
    ):
        reply = bot.handle_voice_message(
            user_text="",
            attachment_parts=[{"inlineData": {"mimeType": "audio/ogg", "data": "AA=="}}],
            media_ctx={"images": [], "audios": [(b"ogg", ".ogg", "audio/ogg")], "extra_texts": []},
            chat_id=123,
            thread_id=None,
        )
        assert "Trascrizione (gemini): Che impegni ho domani?" in reply
        assert "Domani hai Standup alle 09:00." in reply
        # Audio bytes must not be duplicated once transcribed
        passed_parts = mock_turn.call_args.args[1]
        assert all("inlineData" not in p for p in passed_parts)

    # /locale on without whisper returns a clear, helpful message instead of silence
    with (
        patch.object(bot, "transcribe_audio_local", return_value=None),
        patch.object(bot, "get_ai_mode", return_value="on"),
    ):
        reply_local = bot.handle_voice_message(
            user_text="",
            attachment_parts=[{"inlineData": {"mimeType": "audio/ogg", "data": "AA=="}}],
            media_ctx={"images": [], "audios": [(b"ogg", ".ogg", "audio/ogg")], "extra_texts": []},
            chat_id=123,
            thread_id=None,
        )
        assert "Non sono riuscito a trascrivere" in reply_local

