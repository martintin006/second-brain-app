"""Unit and integration tests for the Qwen-only adaptive self-improvement system."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import types
from datetime import datetime, timedelta
from pathlib import Path

_TEST_ROOT = Path(tempfile.mkdtemp(prefix="sb_si_tests_"))
_TEST_REPO = _TEST_ROOT / "repo"
_TEST_CONFIG = _TEST_ROOT / "config"
_TEST_REPO.mkdir(parents=True, exist_ok=True)
_TEST_CONFIG.mkdir(parents=True, exist_ok=True)

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:TEST_TOKEN_SI")
os.environ.setdefault("ALLOWED_USER_ID", "999999")
os.environ.setdefault("GEMINI_API_KEY", "AIzaTEST_SI_KEY")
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

import automation_tuner  # noqa: E402
import code_evolver  # noqa: E402
import feature_proposer  # noqa: E402
import prompt_evolver  # noqa: E402
import self_improver  # noqa: E402
import telemetry  # noqa: E402


def tearDownModule():
    shutil.rmtree(_TEST_ROOT, ignore_errors=True)


def test_telemetry_log_rotate_and_summarize(tmp_path):
    tfile = tmp_path / "telemetry.jsonl"
    now = datetime(2027, 1, 2, 12, 0)

    assert telemetry.log_tool_error("search_vault", "OperationalError", "locked", telemetry_file=tfile)
    assert telemetry.log_tool_error("search_vault", "OperationalError", "locked", telemetry_file=tfile)
    assert telemetry.log_correction("No, always use concise bullets.", telemetry_file=tfile)
    assert telemetry.log_user_command("/tasks list", telemetry_file=tfile)
    assert telemetry.log_heartbeat_phase("daytime_check", changed=False, telemetry_file=tfile)
    assert telemetry.log_heartbeat_phase("daytime_check", changed=True, telemetry_file=tfile)
    assert telemetry.log_worker_task("t1", "Sync", ok=True, elapsed_sec=1.5, telemetry_file=tfile)
    assert telemetry.log_worker_task("t2", "Report", ok=False, elapsed_sec=2.0, error="timeout", telemetry_file=tfile)

    summary = telemetry.summarize_telemetry(since_days=14, telemetry_file=tfile, now_dt=now)
    assert summary["total_events"] == 8
    assert summary["tool_errors"]["search_vault:OperationalError"] == 2
    assert summary["correction_count"] == 1
    assert summary["commands"]["/tasks"] == 1
    assert summary["heartbeat_phases"]["daytime_check"] == {"total": 2, "changed": 1}
    assert summary["worker_ok"] == 1
    assert summary["worker_err"] == 1
    assert summary["worker_errors"] == ["timeout"]

    # Rotation when exceeding max_bytes
    big_file = tmp_path / "big.jsonl"
    big_file.write_text("x" * 200, encoding="utf-8")
    telemetry._rotate_if_needed(big_file, max_bytes=100)
    assert not big_file.exists()
    assert (tmp_path / "big.jsonl.1").exists()


def test_prompt_evolver_auto_apply_and_rollback(tmp_path):
    app = tmp_path / "app"
    bdir = tmp_path / "backups"
    app.mkdir()
    (app / "USER_RULES.md").write_text("# User Rules\n\n- Keep replies short.\n", encoding="utf-8")
    (app / "SYSTEM_PROMPT.md").write_text("# System Prompt\n\nBase instructions.\n", encoding="utf-8")

    summary = {
        "corrections": ["Always reply with timestamps in ISO format."],
        "tool_errors": {"read_file:FileNotFoundError": 3},
    }
    res = prompt_evolver.evolve_prompts(
        summary,
        app_dir=app,
        backup_dir=bdir,
        llm_fn=lambda _: json.dumps({
            "rules_to_add": ["Always use ISO YYYY-MM-DD timestamps."],
            "system_addendum": "Verify a file exists via list_files before calling read_file.",
            "rationale": "Avoid repeated FileNotFoundError calls.",
        }),
        auto_apply=True,
    )
    assert res["ok"] is True
    assert res["changed"] is True
    # SYSTEM_PROMPT.md must NEVER be modified automatically
    assert res["system_updated"] is False
    assert res["system_proposal_saved"] is True
    assert len(res["rules_added"]) == 1
    assert "ISO YYYY-MM-DD" in (app / "USER_RULES.md").read_text(encoding="utf-8")
    assert "Verify a file exists" not in (app / "SYSTEM_PROMPT.md").read_text(encoding="utf-8")
    proposal_path = Path(res["proposal_path"])
    assert proposal_path.exists()
    proposal_data = json.loads(proposal_path.read_text(encoding="utf-8"))
    assert proposal_data["system_auto_applied"] is False
    assert "Verify a file exists" in proposal_data["system_addendum"]

    # Rollback restores previous USER_RULES.md
    assert prompt_evolver.rollback_last_backup("USER_RULES.md", app_dir=app, backup_dir=bdir) is True
    assert "ISO YYYY-MM-DD" not in (app / "USER_RULES.md").read_text(encoding="utf-8")


def test_automation_tuner_adjusts_interval_within_bounds(tmp_path):
    repo = tmp_path / "repo"
    pdir = tmp_path / "proposals"
    repo.mkdir()
    hb = repo / "HEARTBEAT.md"
    hb.write_text("# HB\n- daytime_interval_minutes: 120\n", encoding="utf-8")

    # Low hit rate (0/10) -> increase interval from 120 to 150
    res_up = automation_tuner.tune_automations(
        {"heartbeat_phases": {"daytime_check": {"total": 10, "changed": 0}}},
        repo_dir=repo,
        proposals_dir=pdir,
        auto_apply=True,
    )
    assert res_up["changed"] is True
    assert res_up["new_interval"] == 150
    assert "daytime_interval_minutes: 150" in hb.read_text(encoding="utf-8")

    # High hit rate (9/10) -> decrease interval from 150 to 120
    res_down = automation_tuner.tune_automations(
        {"heartbeat_phases": {"daytime_check": {"total": 10, "changed": 9}}},
        repo_dir=repo,
        proposals_dir=pdir,
        auto_apply=True,
    )
    assert res_down["changed"] is True
    assert res_down["new_interval"] == 120
    assert "daytime_interval_minutes: 120" in hb.read_text(encoding="utf-8")

    # Too few samples -> no change
    res_skip = automation_tuner.tune_automations(
        {"heartbeat_phases": {"daytime_check": {"total": 3, "changed": 0}}},
        repo_dir=repo,
        auto_apply=True,
    )
    assert res_skip["changed"] is False


def test_feature_proposer_announces_first_and_dedupes(tmp_path):
    fdir = tmp_path / "features"
    sent = []

    def fake_send(cid, text, thread_id=None, reply_markup=None):
        sent.append({"cid": cid, "text": text, "markup": reply_markup})

    summary = {"total_events": 10, "commands": {"/tasks": 8}, "corrections": [], "tool_errors": {}}
    llm = lambda _: json.dumps({
        "title": "Evening Task Digest",
        "rationale": "Frequent /tasks usage in the evening.",
        "target_file": "evening_digest.py",
        "plan": "Send a single recap at 20:00 of remaining tasks.",
    })
    prop = feature_proposer.propose_new_feature(
        summary,
        features_dir=fdir,
        llm_fn=llm,
        send_fn=fake_send,
        chat_id=123,
    )
    assert prop is not None
    assert prop["status"] == "pending"
    assert len(sent) == 1
    assert "PROPOSTA NUOVA FEATURE" in sent[0]["text"]
    assert "approve_feature:" in sent[0]["markup"]["inline_keyboard"][0][0]["callback_data"]

    # Duplicate title is skipped
    dup = feature_proposer.propose_new_feature(summary, features_dir=fdir, llm_fn=llm)
    assert dup is None

    updated = feature_proposer.update_feature_status(prop["id"], "approved", features_dir=fdir)
    assert updated["status"] == "approved"


def test_code_evolver_sandbox_validation_pass_and_reject(tmp_path):
    app = tmp_path / "app"
    bdir = tmp_path / "backups"
    (app / "tests").mkdir(parents=True)
    (app / "helper.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (app / "tests" / "test_helper.py").write_text(
        "from helper import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )

    # 1. Broken patch (syntax error) -> rejected, live file untouched
    bad_syntax = code_evolver.apply_validated_patch(
        rel_path="helper.py",
        new_content="def add(a, b):\n    return a + \n",
        summary="broken syntax",
        app_dir=app,
        backup_dir=bdir,
        run_tests=True,
    )
    assert bad_syntax["applied"] is False
    assert "py_compile" in bad_syntax["detail"]
    assert "return a - b" in (app / "helper.py").read_text(encoding="utf-8")

    # 2. Failing test patch -> rejected, live file untouched
    bad_logic = code_evolver.apply_validated_patch(
        rel_path="helper.py",
        new_content="def add(a, b):\n    return a * b\n",
        summary="wrong logic",
        app_dir=app,
        backup_dir=bdir,
        run_tests=True,
    )
    assert bad_logic["applied"] is False
    assert "pytest" in bad_logic["detail"]
    assert "return a - b" in (app / "helper.py").read_text(encoding="utf-8")

    # 3. Valid patch -> validated and auto-applied with backup
    good = code_evolver.apply_validated_patch(
        rel_path="helper.py",
        new_content="def add(a, b):\n    return a + b\n",
        summary="fix add",
        app_dir=app,
        backup_dir=bdir,
        run_tests=True,
    )
    assert good["applied"] is True
    assert "return a + b" in (app / "helper.py").read_text(encoding="utf-8")
    assert any(bdir.glob("helper.py.*.bak"))

    # 4. Path traversal rejected
    esc = code_evolver.apply_validated_patch(
        rel_path="../outside.py",
        new_content="x = 1\n",
        app_dir=app,
        backup_dir=bdir,
    )
    assert esc["applied"] is False

    # 5. Core protected files blocked unless allow_core=True
    for core_rel in ("bot.py", "local_worker.py", "heartbeat.py", "brain/config.py"):
        blocked = code_evolver.apply_validated_patch(
            rel_path=core_rel,
            new_content="x = 1\n",
            app_dir=app,
            backup_dir=bdir,
            run_tests=False,
        )
        assert blocked["applied"] is False
        assert blocked["reason"].startswith("protected_core_file:")


def test_self_improver_adaptive_schedule_and_cycle(tmp_path):
    app = tmp_path / "app"
    repo = tmp_path / "repo"
    app.mkdir()
    repo.mkdir()
    state_file = tmp_path / "si_state.json"
    tfile = tmp_path / "telemetry.jsonl"

    (app / "USER_RULES.md").write_text("# Rules\n\n- Short replies.\n", encoding="utf-8")
    (app / "SYSTEM_PROMPT.md").write_text("# System\n\nBase.\n", encoding="utf-8")
    (repo / "HEARTBEAT.md").write_text("# HB\n- daytime_interval_minutes: 120\n", encoding="utf-8")

    start = datetime(2027, 1, 1, 4, 0)
    state = {"started_at": start.isoformat(), "last_run_at": None, "run_count": 0}

    # Month 1 -> daily cadence
    label_m1, cd_m1 = self_improver.get_current_cadence(state, now_dt=start + timedelta(days=10))
    assert "daily" in label_m1
    assert cd_m1 == timedelta(hours=20)

    # After 30 days -> weekly cadence
    label_m2, cd_m2 = self_improver.get_current_cadence(state, now_dt=start + timedelta(days=35))
    assert label_m2 == "weekly"
    assert cd_m2 == timedelta(days=7)

    # Seed telemetry and run full cycle
    for _ in range(7):
        telemetry.log_heartbeat_phase("daytime_check", changed=False, telemetry_file=tfile)
    telemetry.log_correction("Always include file paths.", telemetry_file=tfile)

    sent = []
    res = self_improver.run_self_improve_cycle(
        app_dir=app,
        repo_dir=repo,
        telemetry_file=tfile,
        state_file=state_file,
        now_dt=start + timedelta(days=2),
        run_code_tests=False,
        send_fn=lambda cid, text, **kw: sent.append(text),
        chat_id=999,
        prompt_llm_fn=lambda _: json.dumps({
            "rules_to_add": ["Always mention updated file paths."],
            "system_addendum": "",
            "rationale": "User preference.",
        }),
        code_llm_fn=lambda _: json.dumps({"none": True}),
        feature_llm_fn=lambda _: json.dumps({
            "title": "Smart Digest",
            "rationale": "Helpful recap.",
            "target_file": "smart_digest.py",
            "plan": "Build evening recap module.",
        }),
    )
    assert res["ok"] is True
    assert res["skipped"] is False
    assert res["prompt"]["changed"] is True
    assert res["automation"]["changed"] is True
    assert res["feature_proposal"] is not None
    # USER_RULES.md canonical target is repo_dir / "USER_RULES.md"
    assert (repo / "USER_RULES.md").exists()
    assert "updated file paths" in (repo / "USER_RULES.md").read_text(encoding="utf-8").lower()
    # Two Telegram messages: feature proposal announcement + auto-applied report
    assert len(sent) == 2

    # Second run 2 hours later in month 1 must be skipped
    res2 = self_improver.run_self_improve_cycle(
        app_dir=app,
        repo_dir=repo,
        telemetry_file=tfile,
        state_file=state_file,
        now_dt=start + timedelta(days=2, hours=2),
        run_code_tests=False,
    )
    assert res2["skipped"] is True

    # Run 22 hours later in month 1 must execute again
    res3 = self_improver.run_self_improve_cycle(
        app_dir=app,
        repo_dir=repo,
        telemetry_file=tfile,
        state_file=state_file,
        now_dt=start + timedelta(days=2, hours=22),
        run_code_tests=False,
        prompt_llm_fn=lambda _: json.dumps({"rules_to_add": [], "system_addendum": "", "rationale": "ok"}),
        code_llm_fn=lambda _: json.dumps({"none": True}),
        feature_llm_fn=lambda _: json.dumps({"none": True}),
    )
    assert res3["skipped"] is False


def test_worker_write_file_normalizes_and_autolinks_before_commit(tmp_path, monkeypatch):
    import local_worker

    vault = tmp_path / "vault"
    proj_dir = vault / "progetti"
    proj_dir.mkdir(parents=True)
    (proj_dir / "Atlas.md").write_text("# Atlas\nMain project note.\n", encoding="utf-8")

    captured = {}

    def fake_write_file(file_path, content, commit_message):
        captured["file_path"] = file_path
        captured["content"] = content
        captured["commit_message"] = commit_message
        dest = vault / file_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
        return "ok"

    monkeypatch.setattr(local_worker, "REPO_DIR", vault)
    monkeypatch.setitem(local_worker.TOOL_MAP, "write_file", fake_write_file)

    # Disable git commit inside backlink update during isolated tmp test
    import brain.memory_tools as mt
    monkeypatch.setattr(mt, "_git_commit_push_unlocked", lambda msg: "skipped")

    local_worker.execute_autonomous_tool(
        "write_file",
        {
            "file_path": "progetti/Summary.md",
            "content": "# Summary\nUpdated notes about Atlas today.\n",
            "commit_message": "Add summary",
        },
        {"external_data_read": False},
    )
    assert "content" in captured
    assert captured["content"].startswith("---\n")
    assert "topic: progetti" in captured["content"]
    assert "[[Atlas]]" in captured["content"]

