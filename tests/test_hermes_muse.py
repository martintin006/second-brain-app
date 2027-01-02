"""Comprehensive unit and integration tests for all 12 Hermes & Muse features."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import types
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

# Isolate env before importing bot/brain modules
_TEST_ROOT = Path(tempfile.mkdtemp(prefix="sb_hm_tests_"))
_TEST_REPO = _TEST_ROOT / "repo"
_TEST_CONFIG = _TEST_ROOT / "config"
_TEST_REPO.mkdir(parents=True, exist_ok=True)
_TEST_CONFIG.mkdir(parents=True, exist_ok=True)

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:TEST_TOKEN_HM")
os.environ.setdefault("ALLOWED_USER_ID", "999999")
os.environ.setdefault("GEMINI_API_KEY", "AIzaTEST_HM_KEY")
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
import capture_router  # noqa: E402
import compactor  # noqa: E402
import deduplicator  # noqa: E402
import entities  # noqa: E402
import indexer  # noqa: E402
import linker  # noqa: E402
import orchestrator  # noqa: E402
import resurfacer  # noqa: E402
import skill_manager  # noqa: E402
import user_rules  # noqa: E402
from brain import queue_tools, registry  # noqa: E402
from tools import mcp_bridge  # noqa: E402
from tools import registry as tools_registry  # noqa: E402


@pytest.fixture
def vault_sandbox(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    db_path = tmp_path / "vault_index.db"
    monkeypatch.setattr(indexer, "VAULT_DIR", vault)
    monkeypatch.setattr(indexer, "VAULT_DB_PATH", db_path)
    monkeypatch.setattr(indexer, "CONFIG_DIR", tmp_path)
    return vault, db_path


@pytest.fixture
def queue_sandbox(tmp_path, monkeypatch):
    monkeypatch.setattr(queue_tools, "TASK_QUEUE_FILE", tmp_path / "task_queue.json")
    monkeypatch.setattr(queue_tools, "TASK_QUEUE_LOCK", tmp_path / "task_queue.lock")
    return tmp_path


# ---------------------------------------------------------------------------
# 1. Hybrid Local Search Index (FTS5 + TF-IDF + tool registration)
# ---------------------------------------------------------------------------
def test_feature_01_search_vault_hybrid_and_tool(vault_sandbox):
    vault, _ = vault_sandbox
    (vault / "solar.md").write_text("# Solar Energy\nPhotovoltaic panels and battery storage sizing.\n", encoding="utf-8")
    (vault / "pasta.md").write_text("# Pasta Recipe\nFresh tomatoes, basil, garlic, olive oil.\n", encoding="utf-8")
    (vault / "wind.md").write_text("# Wind Power\nTurbine storage and renewable grid balancing.\n", encoding="utf-8")

    stats = indexer.index_vault(vault)
    assert stats["indexed"] == 3

    results = indexer.search_vault("battery storage solar", top_k=2)
    assert len(results) == 2
    assert results[0]["title"] == "Solar Energy"
    assert results[0]["tfidf_score"] > 0.0
    assert results[0]["bm25_score"] > 0.0
    assert "snippet" in results[0]

    assert indexer.compute_tfidf_similarity("solar battery panel", "solar battery pack") > 0.5
    assert "search_vault" in registry.TOOL_MAP
    formatted = registry.TOOL_MAP["search_vault"]("Solar", top_k=1)
    assert "Solar Energy" in formatted


# ---------------------------------------------------------------------------
# 2. Self-Improving Skill Library
# ---------------------------------------------------------------------------
def test_feature_02_skill_library_lifecycle(tmp_path):
    skills_dir = tmp_path / "skills"
    saved = skill_manager.save_skill_from_trajectory(
        title="Weekly Email Report",
        actions_log=[
            "search_emails(query='newer_than:7d')",
            "write_file(file_path='reports/weekly.md', content='...')",
        ],
        outcome_summary="Saved weekly summary.",
        skills_dir=skills_dir,
    )
    assert saved is not None and saved.exists()

    # Too short trajectory ignored
    assert skill_manager.save_skill_from_trajectory("Tiny", ["read_file('a.md')"], skills_dir=skills_dir) is None

    matched = skill_manager.match_skills("Please generate the weekly email report", skills_dir=skills_dir)
    assert len(matched) == 1
    assert matched[0].name == "Weekly Email Report"

    injected = skill_manager.inject_matching_skills("Base prompt.", "Run weekly email report", skills_dir=skills_dir)
    assert "Matching Learned Skills" in injected
    assert "search_emails" in injected

    listed = skill_manager.handle_skills_command("list", skills_dir=skills_dir)
    assert "weekly-email-report" in listed

    viewed = skill_manager.handle_skills_command("view weekly-email-report", skills_dir=skills_dir)
    assert "Weekly Email Report" in viewed

    deleted = skill_manager.handle_skills_command("delete weekly-email-report", skills_dir=skills_dir)
    assert "eliminata" in deleted
    assert skill_manager.load_skills(skills_dir) == []


# ---------------------------------------------------------------------------
# 3. Automatic [[WikiLink]] & Backlink Synthesizer
# ---------------------------------------------------------------------------
def test_feature_03_autolink_and_backlinks(tmp_path):
    vault = tmp_path / "vault"
    vault.mkdir()
    alpha = vault / "Alpha Project.md"
    alpha.write_text(
        "---\ntitle: Alpha Project\naliases: [ProjectA, AP]\n---\n\n# Alpha Project\nOverview.\n",
        encoding="utf-8",
    )
    beta = vault / "Beta Notes.md"
    beta.write_text(
        "---\ntitle: Beta Notes\n---\n\n"
        "# Beta Notes\n"
        "Discussed Alpha Project and ProjectA today.\n"
        "Keep [[Alpha Project]] and [Alpha Project](https://example.com/Alpha%20Project) untouched.\n"
        "URL: https://example.com/Alpha Project\n"
        "Inline `Alpha Project` stays plain.\n"
        "```python\nname = 'Alpha Project'\n```\n",
        encoding="utf-8",
    )

    res = linker.synthesize_links_for_note(beta, vault, write=True)
    assert res["updated_source"] is True
    assert "Alpha Project" in res["linked_targets"]
    assert "Alpha Project" in res["updated_backlinks"]

    beta_after = beta.read_text(encoding="utf-8")
    assert "Discussed [[Alpha Project]] and [[Alpha Project]] today." in beta_after
    assert "Inline `Alpha Project` stays plain." in beta_after
    assert "name = 'Alpha Project'" in beta_after
    assert "[[[[Alpha Project]]]]" not in beta_after

    alpha_after = alpha.read_text(encoding="utf-8")
    assert "related:" in alpha_after
    assert "[[Beta Notes]]" in alpha_after

    # Idempotent on second run
    res2 = linker.synthesize_links_for_note(beta, vault, write=True)
    assert res2["updated_backlinks"] == []


# ---------------------------------------------------------------------------
# 4. Rolling Context Compaction
# ---------------------------------------------------------------------------
def test_feature_04_context_compaction():
    assert compactor.estimate_tokens("a" * 400) == 100

    short_msgs = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
    out_short, did_compact = compactor.compact_history(short_msgs, threshold_tokens=4000)
    assert did_compact is False
    assert out_short == short_msgs

    long_msgs = [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"Message {i}: " + ("x" * 2000)}
        for i in range(10)
    ]
    out_long, did_compact_long = compactor.compact_history(
        long_msgs,
        threshold_tokens=4000,
        compact_ratio=0.70,
        summarize_fn=lambda _: "Fact: decided to use SQLite FTS5.",
    )
    assert did_compact_long is True
    assert out_long[0]["content"].startswith("[Session Summary]")
    assert "SQLite FTS5" in out_long[0]["content"]
    # Oldest 7 replaced by 1 summary + latest 3 intact = 4
    assert len(out_long) == 4
    assert out_long[-1] == long_msgs[-1]


# ---------------------------------------------------------------------------
# 5. Autonomous Sub-Agent Task Splitter (Map-Reduce)
# ---------------------------------------------------------------------------
def test_feature_05_map_reduce_orchestrator(queue_sandbox):
    batch = orchestrator.orchestrate_batch_request(
        title="Analyze Emails",
        request_text="Summarize 3 weekly newsletters",
        llm_fn=lambda _: json.dumps([
            "Analyze newsletter 1",
            "Analyze newsletter 2",
            "Analyze newsletter 3",
        ]),
    )
    assert batch["count"] == 3
    parent_id = batch["parent_id"]

    siblings = queue_tools.get_sibling_subtasks(parent_id)
    assert [s["step_index"] for s in siblings] == [1, 2, 3]
    assert all(s["parent_id"] == parent_id for s in siblings)
    assert all(s["subtask_prompt"] for s in siblings)

    # Not ready until all finish
    assert orchestrator.maybe_merge_completed_siblings(parent_id) is None

    for idx, s in enumerate(siblings, start=1):
        queue_tools.record_subtask_output(s["id"], f"Insight {idx}")
        queue_tools.complete_task(s["id"], "done", f"Done {idx}", output=f"Insight {idx}")

    merged = orchestrator.maybe_merge_completed_siblings(
        parent_id,
        merge_llm_fn=lambda prompt: "MERGED: " + str(prompt.count("Insight")),
    )
    assert merged == "MERGED: 3"


# ---------------------------------------------------------------------------
# 6. Entity Resolution & People/Project Dossiers
# ---------------------------------------------------------------------------
def test_feature_06_entity_dossiers(tmp_path):
    vault = tmp_path / "vault"
    payload = json.dumps({
        "people": [{"name": "Mario Rossi", "context": "Reviewed API spec"}],
        "organizations": [{"name": "Acme Corp", "context": "Signed pilot"}],
        "projects": [{"name": "Hermes Core", "context": "Phase 1 kickoff"}],
    })
    res1 = entities.process_text_for_entities(
        "Meeting with Mario Rossi from Acme Corp about Hermes Core.",
        vault_dir=vault,
        date_str="2027-01-02",
        llm_fn=lambda _: payload,
    )
    assert len(res1["updated_dossiers"]) == 3
    mario = vault / "People" / "Mario Rossi.md"
    hermes = vault / "Projects" / "Hermes Core.md"
    assert mario.exists() and hermes.exists()
    m_txt = mario.read_text(encoding="utf-8")
    assert "last_seen: \"2027-01-02\"" in m_txt
    assert "mentions: 1" in m_txt
    assert "- 2027-01-02: Reviewed API spec" in m_txt

    # Re-running identical text avoids duplicate bullet
    res2 = entities.process_text_for_entities(
        "Same note",
        vault_dir=vault,
        date_str="2027-01-02",
        llm_fn=lambda _: payload,
    )
    assert len(res2["updated_dossiers"]) == 0
    assert len(res2["skipped_duplicates"]) == 3


# ---------------------------------------------------------------------------
# 7. Contradiction, Stale Task & Orphan Note Auditor
# ---------------------------------------------------------------------------
def test_feature_07_auditor_orphans_stale_contradictions(vault_sandbox):
    vault, _ = vault_sandbox
    old_ts = (datetime.now() - timedelta(days=20)).timestamp()

    orphan = vault / "lonely.md"
    orphan.write_text("# Lonely Note\n- [ ] Follow up with vendor\n", encoding="utf-8")
    os.utime(orphan, (old_ts, old_ts))

    a = vault / "plan_a.md"
    a.write_text("# Release Plan A\nLaunch budget 5000 EUR on 2027-03-01.\nSee [[plan_b]].\n", encoding="utf-8")
    b = vault / "plan_b.md"
    b.write_text("# Release Plan B\nLaunch budget 9000 EUR on 2027-04-15.\n", encoding="utf-8")

    indexer.index_vault(vault)

    conflicts = auditor.check_contradictions(
        a,
        content=a.read_text(encoding="utf-8"),
        top_k=3,
    )
    assert len(conflicts) >= 1

    sent_msgs = []
    report = auditor.run_vault_audit(
        vault,
        stale_days=14,
        contradictions=conflicts,
        send_fn=lambda chat, text, **kw: sent_msgs.append(text),
        chat_id=123,
    )
    assert "lonely.md" in report["orphans"]
    assert "plan_a.md" not in report["orphans"]
    assert len(report["stale_tasks"]) == 1
    assert report["digest_path"].exists()
    assert len(sent_msgs) == 1
    assert "Audit-Digest.md" in sent_msgs[0]


# ---------------------------------------------------------------------------
# 8. Proactive Resurfacing & Serendipity Engine
# ---------------------------------------------------------------------------
def test_feature_08_resurfacer_contextual_flashback(vault_sandbox):
    vault, _ = vault_sandbox
    old_note = vault / "old_kubernetes.md"
    old_note.write_text("# Kubernetes Scaling\nOld notes on Kubernetes cluster autoscaling.\n", encoding="utf-8")
    old_ts = (datetime.now() - timedelta(days=45)).timestamp()
    os.utime(old_note, (old_ts, old_ts))

    fresh_note = vault / "recent_kubernetes.md"
    fresh_note.write_text("# Kubernetes Today\nRecent Kubernetes meeting notes.\n", encoding="utf-8")

    indexer.index_vault(vault)
    sent = []
    res = resurfacer.run_resurfacer(
        vault_dir=vault,
        calendar_events_text="10:00 Kubernetes cluster review meeting",
        min_age_days=30,
        top_k=3,
        send_fn=lambda cid, text, **kw: sent.append(text),
        chat_id=42,
    )
    assert res["sent"] is True
    assert len(res["flashbacks"]) == 1
    assert "old_kubernetes.md" in res["flashbacks"][0]["file_path"]
    assert "CONTEXTUAL FLASHBACK" in sent[0]


# ---------------------------------------------------------------------------
# 9. Episodic User Modeling & Rule Extractor
# ---------------------------------------------------------------------------
def test_feature_09_user_rules_detector_and_update(tmp_path):
    assert user_rules.is_corrective_message("No, always use metric units.") is True
    assert user_rules.is_corrective_message("Instead of tables, use bullet points.") is True
    assert user_rules.is_corrective_message("Da ora in poi usa sempre date ISO.") is True
    assert user_rules.is_corrective_message("Ricorda di citare il file aggiornato.") is True
    assert user_rules.is_corrective_message("Ricorda che lavoro in remoto il venerdi.") is True
    assert user_rules.is_corrective_message("Preferisco che rispondi in punti elenco.") is True
    assert user_rules.is_corrective_message("Non usare mai tabelle Markdown.") is True
    # Avoid false positives on regular questions containing "sempre", "mai", or "invece"
    assert user_rules.is_corrective_message("What is the weather tomorrow?") is False
    assert user_rules.is_corrective_message("Come mai oggi piove?") is False
    assert user_rules.is_corrective_message("Il meteo dice sempre pioggia?") is False
    assert user_rules.is_corrective_message("Controlli invece il calendario di domani?") is False

    # Canonical path resolves to REPO_DIR / USER_RULES.md (falling back to APP_DIR when missing for read)
    fake_repo = tmp_path / "vault"
    fake_repo.mkdir()
    assert user_rules.resolve_user_rules_path(repo_dir=fake_repo, for_write=True) == fake_repo / "USER_RULES.md"
    assert user_rules.resolve_user_rules_path(repo_dir=fake_repo, for_write=False) == user_rules.DEFAULT_USER_RULES_PATH

    rules_file = tmp_path / "USER_RULES.md"
    r1 = user_rules.apply_user_rule(
        "Always format dates as ISO YYYY-MM-DD",
        rules_path=rules_file,
    )
    assert r1["total"] == 1

    # Superseded rule replaces the old one cleanly
    r2 = user_rules.apply_user_rule(
        "No, always format dates as ISO YYYY-MM-DD in UTC",
        rules_path=rules_file,
    )
    assert len(r2["removed"]) == 1
    assert r2["total"] == 1

    injected = user_rules.inject_user_rules("System prompt", rules_path=rules_file)
    assert "USER_RULES.md" in injected
    assert "YYYY-MM-DD" in injected


# ---------------------------------------------------------------------------
# 10. Semantic Note Deduplicator & Inbox Merger
# ---------------------------------------------------------------------------
def test_feature_10_inbox_deduplicator(vault_sandbox):
    vault, _ = vault_sandbox
    inbox = vault / "Inbox"
    inbox.mkdir()

    canonical = vault / "python_tips.md"
    canonical.write_text(
        "# Python Tips\n\n## Performance\nUse generators for streaming large files efficiently.\n"
        "Profile CPU bottlenecks with cProfile before optimizing code.\n"
        "Always benchmark memory usage with tracemalloc on big datasets.\n",
        encoding="utf-8",
    )
    dup = inbox / "python_note_dup.md"
    dup.write_text(
        "# Python Tips\nUse generators for streaming large files efficiently.\n"
        "Profile CPU bottlenecks with cProfile before optimizing code.\n"
        "Always benchmark memory usage with tracemalloc on big datasets.\n"
        "Prefer pathlib.\n",
        encoding="utf-8",
    )

    indexer.index_vault(vault)
    res = deduplicator.deduplicate_inbox(vault, threshold=0.80, commit_git=False)
    assert res["scanned"] == 1
    assert len(res["merged"]) == 1
    assert not dup.exists()
    archived = vault / "Archive" / "Merged" / "python_note_dup.md"
    assert archived.exists()

    merged_text = canonical.read_text(encoding="utf-8")
    assert "## Performance" in merged_text
    assert "Prefer pathlib." in merged_text


# ---------------------------------------------------------------------------
# 11. Standardized Tool Registry & MCP-Lite Bridge
# ---------------------------------------------------------------------------
def test_feature_11_tool_registry_and_mcp_bridge(tmp_path):
    # Built-in modular tools auto-registered on package import
    exported = tools_registry.export_openai_tools()
    names = {item["function"]["name"] for item in exported}
    assert {"search_vault", "search_notes", "list_files", "read_file", "write_file",
            "list_events", "create_event", "search_emails", "read_email", "create_draft"} <= names

    # Custom decorator registration
    @tools_registry.register_tool(
        name="echo_test_tool",
        description="Echoes text back.",
        schema={"type": "object", "properties": {"msg": {"type": "string"}}, "required": ["msg"]},
        group="test",
    )
    def _echo(msg: str) -> str:
        return f"ECHO:{msg}"

    assert tools_registry.execute_registered_tool("echo_test_tool", {"msg": "hi"}) == "ECHO:hi"
    tools_registry.unregister_tool("echo_test_tool")

    # Minimal stdio JSON-RPC 2.0 MCP-Lite server script
    srv_script = tmp_path / "fake_mcp.py"
    srv_script.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    mid, method = req.get('id'), req.get('method')\n"
        "    if method == 'tools/list':\n"
        "        res = {'tools': [{'name': 'mcp_add', 'description': 'Add two ints', "
        "'inputSchema': {'type': 'object', 'properties': {'a': {'type': 'integer'}, 'b': {'type': 'integer'}}}}]}\n"
        "    elif method == 'tools/call':\n"
        "        args = req.get('params', {}).get('arguments', {})\n"
        "        res = {'sum': args.get('a', 0) + args.get('b', 0)}\n"
        "    else:\n"
        "        res = {}\n"
        "    sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': mid, 'result': res}) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )
    cfg_path = tmp_path / "tools_config.json"
    cfg_path.write_text(
        json.dumps({"servers": [{"name": "math", "command": [sys.executable, str(srv_script)]}]}),
        encoding="utf-8",
    )

    loaded_names, clients = mcp_bridge.load_external_tools(config_path=cfg_path, register=True)
    try:
        assert "mcp_add" in loaded_names
        out = tools_registry.execute_registered_tool("mcp_add", {"a": 19, "b": 23})
        assert out == {"sum": 42}
    finally:
        for c in clients:
            c.stop()
        tools_registry.clear_registry(source="mcp:math")


# ---------------------------------------------------------------------------
# 12. Multi-Intent Voice & Quick-Capture Router
# ---------------------------------------------------------------------------
def test_feature_12_capture_router(tmp_path):
    vault = tmp_path / "vault"
    payload = json.dumps({
        "notes": [{"title": "Idea", "content": "Build local indexer"}],
        "tasks": [{"title": "Buy coffee", "due_date": "2027-01-03"}],
        "calendar_events": [{"summary": "Team sync", "start_iso": "2027-01-04T10:00", "end_iso": "2027-01-04T11:00"}],
    })
    res = capture_router.route_capture(
        "Note idea, buy coffee tomorrow, team sync Monday",
        vault_dir=vault,
        llm_fn=lambda _: payload,
        calendar_handler=lambda ev: f"Created event: {ev['summary']}",
    )
    assert len(res["dispatched"]["notes"]) == 1
    assert len(res["dispatched"]["tasks"]) == 1
    assert len(res["dispatched"]["calendar_events"]) == 1
    assert "RICEVUTA ACQUISIZIONE RAPIDA" in res["receipt"]
    assert "Buy coffee" in (vault / "tasks.md").read_text(encoding="utf-8")
    assert "Build local indexer" in (vault / "inbox.md").read_text(encoding="utf-8")
